"""Production read-only diagnostic; live observations are not an atomic snapshot."""
from __future__ import annotations

import argparse
import contextlib
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
import time
from collections import Counter

from . import __version__, config, database, lifecycle, native_schema, workers, storage, monitor

SECTIONS=('host','services','logs','database','storage','cameras','queues','archive')
LEVEL={'OK':0,'SKIP':0,'WARN':1,'UNKNOWN':1,'FAIL':2}
COMMAND='PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/opt/sunhill-nvr/current/app /usr/bin/python3 -m sunhill_nvr.system_audit'
LOG_PATTERNS={
    'db_disconnect':r'Server has gone away|ConnectionUnusable|Lost connection',
    'lock_contention':r'RetentionBusy|deadlock|lock wait timeout',
    'recording':r'RTSP.*(?:error|timeout)|i/o timeout|DESCRIBE.*404|archive duration unresolved|non.monoton.*DTS|timestamp.*(?:error|discontinuity)',
    'rotation':r'oldest unindexed recording|rotation.*(?:blocked|error|failed)',
    'backup_export':r'(?:backup|export).*(?:error|failed|incomplete)',
    'io':r'No space left|I/O error|read-only file system|out of memory|oom.kill',
    'exception':r'Traceback|\b(?:ERROR|CRITICAL|FATAL)\b',
}


def clean(value):
    return ''.join(c if c.isprintable() else '?' for c in str(value))[:1200]


def result(name,status,detail,command=None):
    if status not in LEVEL:raise ValueError('invalid status')
    return {'name':clean(name),'status':status,'detail':clean(detail),'command':command}


def gb(n):return f'{int(n or 0)/1e9:.2f} GB ({int(n or 0):,} B)'


def run(cmd,timeout=15):
    return subprocess.run(cmd,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,text=True,timeout=timeout,check=False)


def db_rows(db,sql,params=()):return db.execute(sql,params).fetchall()


def scalar(db,sql,params=()):return db.execute(sql,params).fetchone()[0]


def detail_cmd(args,section):
    return COMMAND+' --config '+shlex.quote(str(args.config))+' --only '+section+' --hours '+str(args.hours)+' --timeout '+str(args.timeout)+' --archive-timeout '+str(args.archive_timeout)+(' --deep-db' if getattr(args,'deep_db',False) else '')


def host(args,cfg):
    rows=[]
    release=Path('/opt/sunhill-nvr/current')
    if release.exists():
        installed=release.resolve().name
        rows.append(result('Wersja', 'OK' if installed==__version__ else 'WARN',f'kod={__version__}, current={installed}', 'readlink -f /opt/sunhill-nvr/current'))
        try:
            from .release import _matches_existing
            base=release.resolve(strict=True); manifest=json.loads((base/'manifest.json').read_text())
            valid=base.parent==Path('/opt/sunhill-nvr/releases').resolve() and manifest.get('version')==installed and _matches_existing(base,manifest)
            rows.append(result('Integralność zainstalowanego wydania','OK' if valid else 'WARN','Porównanie plików z lokalnym manifestem, nie weryfikacja podpisu'))
        except (OSError,ValueError,TypeError):rows.append(result('Integralność wydania','UNKNOWN','Brak poprawnego manifestu'))
    else:rows.append(result('Wersja','UNKNOWN',f'kod={__version__}; brak standardowego current'))
    try:
        mem={k.split(':')[0]:int(k.split()[1])*1024 for k in Path('/proc/meminfo').read_text().splitlines() if len(k.split())>=3 and k.split()[1].isdigit() and k.split()[2]=='kB'}
        total=mem['MemTotal']; available=mem['MemAvailable']; cpu=len(os.sched_getaffinity(0)); load=os.getloadavg()[0]
        rows.append(result('CPU/RAM','WARN' if available/total<.10 or load>cpu else 'OK',f'CPU={cpu}, load1={load:.2f}; RAM dostępna {gb(available)} / {gb(total)}; swap wolny {gb(mem.get("SwapFree",0))}', 'free -h; uptime; vmstat 1 5'))
    except (OSError,KeyError,ValueError):rows.append(result('CPU/RAM','UNKNOWN','Brak danych /proc','free -h; uptime'))
    for key in ('cpu','memory','io'):
        try:
            text=Path('/proc/pressure',key).read_text(); pressure={line.split()[0]:float(re.search(r'avg10=([0-9.]+)',line)[1]) for line in text.splitlines()}
            rows.append(result('PSI '+key,'WARN' if pressure.get('full',0)>5 or pressure.get('some',0)>25 else 'OK',str(pressure),f'cat /proc/pressure/{key}'))
        except (OSError,ValueError,TypeError):rows.append(result('PSI '+key,'UNKNOWN','Niedostępne'))
    try:
        p=run(['timedatectl','show','-p','NTPSynchronized','--value'])
        rows.append(result('NTP','UNKNOWN' if p.returncode else 'OK' if p.stdout.strip()=='yes' else 'WARN',p.stdout.strip() or 'brak danych','timedatectl status'))
    except (OSError,subprocess.TimeoutExpired):rows.append(result('NTP','UNKNOWN','Niedostępne','timedatectl status'))
    return rows


def services(args,cfg):
    from . import stream_health
    rows=[]
    names=['mariadb.service','nginx.service',*lifecycle.ACTIVE,'sunhill-upgrade-apply.timer']
    for unit in names:
        cmd=['systemctl','show',unit,'-p','LoadState','-p','ActiveState','-p','SubState','-p','NRestarts','-p','MainPID','-p','Result']
        try:
            p=run(cmd); data=dict(line.split('=',1) for line in p.stdout.splitlines() if '=' in line)
            active=data.get('ActiveState'); loaded=data.get('LoadState')
            # go2rtc can deliberately be inactive with no camera configuration.
            optional=unit=='sunhill-go2rtc.service' and not Path('/opt/sunhill-nvr/control/current/go2rtc.json').is_file()
            status='UNKNOWN' if not active else 'OK' if active=='active' and loaded=='loaded' else 'WARN' if optional or unit=='sunhill-upgrade-apply.timer' else 'FAIL'
            if status=='OK' and int(data.get('NRestarts','0') or 0)>0:status='WARN'
            rows.append(result(unit,status,', '.join(k+'='+data[k] for k in ('ActiveState','SubState','MainPID','NRestarts','Result') if k in data) or 'systemctl niedostępny', 'systemctl status '+unit+' --no-pager'))
        except (OSError,ValueError,subprocess.TimeoutExpired):rows.append(result(unit,'UNKNOWN','Nie można odczytać systemd','systemctl status '+unit+' --no-pager'))
    # Loopback health endpoints are existing read-only installation probes.
    import http.client
    for port,path,label in [(8088,'/internal/health','Web API'),(8089,'/internal/health','Media API'),(8080,'/','Nginx')]:
        conn=http.client.HTTPConnection('127.0.0.1',port,timeout=3)
        try:
            conn.request('GET',path,headers={'Host':cfg.hostname}); response=conn.getresponse(); body=response.read(1024)
            valid=response.status==200 and (body==b'{"status":"ok"}' if port!=8080 else response.getheader('Content-Type','').startswith('text/html'))
            rows.append(result(label+' HTTP','OK' if valid else 'FAIL',f'HTTP {response.status} na loopback:{port}', 'curl --max-time 5 -i '+shlex.quote(f'http://127.0.0.1:{port}{path}')+' -H '+shlex.quote('Host: '+cfg.hostname)))
        except (OSError,http.client.HTTPException):rows.append(result(label+' HTTP','FAIL','Brak odpowiedzi loopback'))
        finally:conn.close()
    # Controller is oneshot; an inactive successful run is normal.
    try:
        p=run(['systemctl','show','sunhill-controller.service','-p','Result','-p','ActiveState']); data=dict(line.split('=',1) for line in p.stdout.splitlines() if '=' in line)
        rows.append(result('Controller (oneshot)','UNKNOWN' if not data else 'OK' if data.get('Result')=='success' and data.get('ActiveState')!='failed' else 'FAIL',str(data),'journalctl -u sunhill-controller.service -n 100 --no-pager'))
    except (OSError,subprocess.TimeoutExpired):rows.append(result('Controller','UNKNOWN','systemd niedostępny'))
    rows.append(result('go2rtc RTSP TCP','OK' if stream_health.gateway_available() else 'FAIL','127.0.0.1:8554','ss -lntp | grep :8554'))
    try:
        info=cfg.activity_socket.lstat(); ok=stat.S_ISSOCK(info.st_mode)
        rows.append(result('Activity helper socket','OK' if ok else 'FAIL','socket istnieje' if ok else 'nie jest socketem','systemctl status sunhill-activity.service --no-pager'))
    except OSError:rows.append(result('Activity helper socket','FAIL','brak socketu','systemctl status sunhill-activity.service --no-pager'))
    return rows


def logs(args,cfg):
    rows=[]
    for unit in ['mariadb.service','nginx.service',*[n for n in lifecycle.ACTIVE if n.endswith('.service')],'sunhill-controller.service','sunhill-upgrade-apply.service']:
        command=f'journalctl -u {unit} --since "{args.hours} hours ago" --no-pager'
        try:
            p=run(['journalctl','-u',unit,'--since',f'{args.hours} hours ago','-n','10001','--output=json','--no-pager','--quiet'],timeout=25)
            if p.returncode:rows.append(result(unit+' logi','UNKNOWN','journalctl niedostępny',command));continue
            counts=Counter(); total=0; invalid=0
            for line in p.stdout.splitlines():
                try:record=json.loads(line);msg=record.get('MESSAGE','');priority=int(record.get('PRIORITY',6))
                except (ValueError,TypeError):invalid+=1;continue
                total+=1
                if priority<=3:counts['priority_error']+=1
                elif priority==4:counts['priority_warning']+=1
                if isinstance(msg,str):
                    for key,pattern in LOG_PATTERNS.items():
                        if re.search(pattern,msg,re.I):counts[key]+=1
            limited=total>=10001 or invalid>0
            status='WARN' if counts else 'UNKNOWN' if limited or not total else 'OK'
            rows.append(result(unit+' logi',status,f'{total} wpisów / {args.hours} h; {dict(counts)}'+('; odczyt niepełny' if limited else '')+('; brak wpisów' if not total else ''),command))
        except (OSError,subprocess.TimeoutExpired):rows.append(result(unit+' logi','UNKNOWN','odczyt logów nieukończony',command))
    # Kernel errors can reveal drive errors or OOM without an application log.
    try:
        p=run(['journalctl','-k','--since',f'{args.hours} hours ago','-p','warning','-n','1001','--no-pager','--quiet'])
        count=len(p.stdout.splitlines()); rows.append(result('Kernel warning/error','UNKNOWN' if p.returncode else 'WARN' if count else 'OK',f'{count} linii (limit 1001)','journalctl -k -p warning --since "'+str(args.hours)+' hours ago" --no-pager'))
    except (OSError,subprocess.TimeoutExpired):rows.append(result('Kernel log','UNKNOWN','odczyt niedostępny'))
    return rows


def database_checks(args,cfg,db):
    rows=[]; sqlcmd='mariadb '+shlex.quote(cfg.mariadb.database)
    version,name,revision=db.execute('SELECT VERSION(),DATABASE(),(SELECT revision FROM schema_revision WHERE id=1)').fetchone()
    rows.append(result('MariaDB połączenie / rewizja','OK' if revision==native_schema.SCHEMA_REVISION and name==cfg.mariadb.database else 'FAIL',f'{version}, {name}, schema={revision}'))
    tables=db_rows(db,"SELECT TABLE_NAME,ENGINE,TABLE_ROWS,DATA_LENGTH,INDEX_LENGTH,DATA_FREE FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() AND TABLE_TYPE='BASE TABLE' ORDER BY DATA_LENGTH+INDEX_LENGTH DESC,TABLE_NAME")
    expected={n for n,_ in native_schema.statements()}; found={t[0] for t in tables}; bad=[t[0] for t in tables if t[1]!='InnoDB']
    rows.append(result('Schemat / silniki','OK' if expected==found and not bad else 'FAIL',f'{len(found)}/{len(expected)}; braki={sorted(expected-found)}; dodatkowe={sorted(found-expected)}; nie-InnoDB={bad}',sqlcmd+' -e "SHOW TABLE STATUS"'))
    data=sum(int(t[3] or 0) for t in tables); indexes=sum(int(t[4] or 0) for t in tables)
    rows.append(result('ROZMIAR BAZY (alokacja InnoDB)','OK',f'Razem {gb(data+indexes)}; dane {gb(data)}; indeksy {gb(indexes)}; wartości szacunkowe'))
    for name,engine,count,d,i,f in tables:
        rows.append(result('Tabela '+name,'OK' if engine=='InnoDB' else 'FAIL',f'razem {gb((d or 0)+(i or 0))}; dane {gb(d)}; indeksy {gb(i)}; DATA_FREE {gb(f)}; ~{count} rekordów'))
    try:
        cols=db_rows(db,"SELECT TABLE_NAME,COLUMN_NAME FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=DATABASE()")
        actual=set(cols); expected_cols={(table,col) for table,ddl in native_schema.statements() for col in re.findall(r'(?m)^\s+`([a-z_]+)`\s+',ddl)} | {('sunhill_runtime_locks','name')}
        missing=sorted(expected_cols-actual)
        rows.append(result('Kolumny schematu','FAIL' if missing else 'OK',f'brakujące: {missing}; {len(expected_cols)} oczekiwanych'))
    except Exception as exc:rows.append(result('Kolumny schematu','UNKNOWN',type(exc).__name__))
    rows.append(result('DATA_FREE','OK','Raport per tabela; nie sumować (możliwy wspólny tablespace). Nie jest to gwarantowany odzysk miejsca z systemu plików.'))
    # Real allocated disk bytes of the selected schema directory, not global DB files.
    datadir=Path(scalar(db,'SELECT @@datadir')); directory=datadir/cfg.mariadb.database
    for label,path in [('Katalog schematu na dysku',directory),('Cały datadir MariaDB na dysku',datadir)]:
        try:
            if not path.is_dir() or path.is_symlink():raise OSError('inaccessible directory')
            p=run(['du','-s','-x','-B1','--',str(path)],timeout=40)
            allocated=int(p.stdout.split()[0]) if p.returncode==0 else None
            rows.append(result(label,'OK' if allocated is not None else 'UNKNOWN',gb(allocated) if allocated is not None else 'brak uprawnień lub niepełny odczyt','du -shx -- '+shlex.quote(str(path))))
        except (OSError,ValueError,IndexError,subprocess.TimeoutExpired):rows.append(result(label,'UNKNOWN','nie można odczytać pełnego rozmiaru','du -shx -- '+shlex.quote(str(path))))
    try:
        st=dict(db_rows(db,"SELECT VARIABLE_NAME,VARIABLE_VALUE FROM information_schema.GLOBAL_STATUS WHERE VARIABLE_NAME IN ('Uptime','Threads_connected','Threads_running','Max_used_connections','Innodb_row_lock_current_waits','Innodb_row_lock_waits','Innodb_deadlocks','Aborted_clients','Aborted_connects','Slow_queries')")); limit=int(scalar(db,'SELECT @@max_connections'))
        st={k.lower():int(v) for k,v in st.items()}; peak=st.get('max_used_connections'); current=st.get('threads_connected')
        rows.append(result('Połączenia MariaDB','UNKNOWN' if peak is None or current is None else 'WARN' if max(peak,current)>=limit*.8 else 'OK',f'limit={limit}, teraz={current}, maksimum od startu={peak}, aktywne={st.get("threads_running")}', 'mariadb -e "SHOW GLOBAL STATUS LIKE \'%connections%\'"'))
        rows.append(result('Blokady / błędy MariaDB','WARN' if any(st.get(k,0)>0 for k in ('innodb_row_lock_current_waits','innodb_deadlocks','aborted_clients','aborted_connects')) else 'OK',f'liczniki od startu: {st}', 'mariadb -e "SHOW ENGINE INNODB STATUS\\G"'))
    except Exception as exc:rows.append(result('Liczniki MariaDB','UNKNOWN',type(exc).__name__,'mariadb -e "SHOW GLOBAL STATUS"'))
    checks={
        'Osierocone recording_identity':'SELECT COUNT(*) FROM recording_identity i LEFT JOIN recordings r ON r.relative_path=i.relative_path WHERE r.id IS NULL',
        'Osierocone recording_stream_info':'SELECT COUNT(*) FROM recording_stream_info i LEFT JOIN recordings r ON r.relative_path=i.relative_path WHERE r.id IS NULL',
        'Brak tożsamości nagrań':'SELECT COUNT(*) FROM recordings r LEFT JOIN recording_identity i ON r.relative_path=i.relative_path WHERE i.relative_path IS NULL',
        'Nieprawidłowe rozmiary/czasy nagrań':'SELECT COUNT(*) FROM recordings WHERE file_size<=0 OR duration<=0 OR duration>86400 OR utc_first IS NULL',
        'Kamery bez konfiguracji':'SELECT COUNT(*) FROM cameras c LEFT JOIN camera_details d ON c.id=d.camera_id WHERE d.camera_id IS NULL',
        'Licznik ID poniżej maksymalnego ID':'SELECT COUNT(*) FROM archive_recording_sequence WHERE highwater < (SELECT COALESCE(MAX(id),0) FROM recordings)',
        'Brak licznika ID':'SELECT IF(COUNT(*)=1,0,1) FROM archive_recording_sequence WHERE id=1',
        'Nieprawidłowe sumy SHA-256 backupu':"SELECT COUNT(*) FROM backup_files WHERE size<=0 OR sha256 NOT REGEXP '^[0-9a-fA-F]{64}$'",
        'Nieprawidłowe zakresy zdarzeń':'SELECT COUNT(*) FROM event_markers WHERE ended_at<started_at OR last_seen<started_at',
        'Brak wymaganych blokad SQL':"SELECT 4-COUNT(*) FROM sunhill_runtime_locks WHERE name IN ('archive','export','backup','authorization')",
        'Niepoprawne rezerwacje backupu':"SELECT COUNT(*) FROM backup_segments WHERE (state='uploading')<>(owner IS NOT NULL) OR (state='completed')<>(sha256 IS NOT NULL)",
    }
    for title,sql in checks.items():
        try:
            count=scalar(db,sql);rows.append(result(title,'WARN' if count else 'OK',f'{count} niezgodności',sqlcmd+' -e '+shlex.quote(sql)))
        except Exception as exc:rows.append(result(title,'UNKNOWN',type(exc).__name__,sqlcmd+' -e '+shlex.quote(sql)))
    if args.deep_db:
        for table,column in [('camera_metadata_history','objects_json'),('camera_motion_history','objects_json'),('camera_metadata_latest','objects_json'),('camera_motion_latest','objects_json'),('camera_metadata_options','rules_json')]:
            sql=f'SELECT COUNT(*) FROM {table} WHERE JSON_VALID({column})=0'
            try:
                count=scalar(db,sql);rows.append(result(table+' JSON','WARN' if count else 'OK',f'{count} niepoprawnych rekordów',sqlcmd+' -e '+shlex.quote(sql)))
            except Exception as exc:rows.append(result(table+' JSON','UNKNOWN',type(exc).__name__,sqlcmd+' -e '+shlex.quote(sql)))
    else:rows.append(result('Pełna kontrola JSON historii AI','SKIP','Opcjonalna kosztowna kontrola wszystkich rekordów',COMMAND+' --only database --deep-db'))
    return rows


def storage_checks(args,cfg,db):
    rows=[]
    try:
        guard=workers.storage_guard(db,cfg.archive); ok=guard()
        rows.append(result('Archiwum mount','OK' if ok else 'FAIL',str(cfg.archive),'findmnt -T '+shlex.quote(str(cfg.archive))))
    except Exception as exc:rows.append(result('Archiwum mount','FAIL',type(exc).__name__,'findmnt -T '+shlex.quote(str(cfg.archive))))
    minimum,buffer=workers.storage_limits(db,cfg)
    emergency=workers.recording_minimum_free(db,cfg)
    for name,path in [('Archiwum',cfg.archive),('Staging',cfg.staging),('Eksport',cfg.exports),('Baza (datadir)',Path(scalar(db,'SELECT @@datadir'))),('System',Path('/'))]:
        try:
            s=storage.space_for(path)
            free=s.free_for_service
            ratio=free/max(1,s.total)
            detail=f'{gb(free)} / {gb(s.total)} ({ratio:.2%})'
            if name in ('Archiwum','Staging'):
                state='FAIL' if free<emergency else 'WARN' if free<minimum+buffer or ratio<.10 else 'OK'
                detail+=f', próg nagrywania {gb(emergency)}, minimum rotacji {gb(minimum)}, cel {gb(minimum+buffer)}'
            else:
                state='FAIL' if ratio<.01 else 'WARN' if ratio<.10 else 'OK'
            rows.append(result(name+' wolne miejsce',state,detail,'df -hT -- '+shlex.quote(str(path))))
        except (OSError,ValueError):rows.append(result(name+' wolne miejsce','UNKNOWN','ścieżka niedostępna','df -hT'))
    return rows


def cameras(args,cfg,db):
    from . import recording_settings,health_service,stream_health,recording_quality,files,clock_service,media,pending_index
    now=int(time.time()); segment=recording_settings.segment_seconds(db); stale=health_service.recording_threshold(health_service.stale_threshold(db),segment)
    rows=[]; cameras=db_rows(db,'''SELECT c.slug,c.enabled,d.record_mode,d.recording_since,h.state,h.last_checked,s.state,s.checked_at,d.clock_checked,d.clock_offset,d.clock_error IS NOT NULL,d.onvif_url IS NOT NULL FROM cameras c LEFT JOIN camera_details d ON c.id=d.camera_id LEFT JOIN camera_health h ON h.camera_id=c.id LEFT JOIN stream_health s ON s.camera_id=c.id ORDER BY c.slug''')
    rows.append(result('Kamery','OK' if cameras else 'WARN',f'{len(cameras)} skonfigurowanych; segment {segment} s; próg świeżości {stale} s'))
    for slug,enabled,mode,started,hstate,hchecked,sstate,schecked,clock,offset,clockerror,onvif in cameras:
        active=bool(enabled and mode=='rtsp'); command=detail_cmd(args,'archive')+' --camera '+shlex.quote(slug)
        last=db.execute('SELECT relative_path,utc_first,utc_second,duration,mtime_ns FROM recordings WHERE camera=? ORDER BY mtime_ns DESC,id DESC LIMIT 1',(slug,)).fetchone()
        count,oldest,newest,size=db.execute('SELECT COUNT(*),MIN(local_time),MAX(local_time),COALESCE(SUM(file_size),0) FROM recordings WHERE camera=?',(slug,)).fetchone()
        rows.append(result(slug+' indeks','WARN' if active and not count else 'OK',f'{count} rekordów; {oldest} .. {newest}; {gb(size)}',command))
        if active:
            try:
                end=recording_quality.recording_end(*last,now) if last else None
                status=monitor.camera_status(enabled=True,reachable=None,last_recording=end,now=now,stale_after=stale,started=started or 0).state.value
                fd,info=files.open_confined(cfg.archive,last[0]) if last else (None,None)
                if fd is not None:os.close(fd)
                if last and last[0] not in pending_index.indexed_many(db,{last[0]:info}):status='identity_mismatch'
                rows.append(result(slug+' ostatnie nagranie','OK' if status=='recording' else 'WARN' if status=='waiting' else 'FAIL',f'{status}; wiek={now-end if end is not None else None}s; fizyczny plik={bool(info)}',command))
            except (OSError,ValueError,TypeError,RuntimeError,OverflowError):rows.append(result(slug+' ostatnie nagranie','FAIL','brak pliku lub nieprawidłowa tożsamość/czas',command))
        else:rows.append(result(slug+' nagrywanie','SKIP','kamera wyłączona lub record_mode=none'))
        if active and not args.quick:
            try:
                from . import recording_gaps
                from datetime import datetime
                from zoneinfo import ZoneInfo
                zone=ZoneInfo(cfg.timezone); cutoff=now-segment-120; day=datetime.fromtimestamp(cutoff,zone).date()
                gap=recording_gaps.report(db,slug,day,zone,as_of=cutoff,threshold=5)
                relevant=[g for g in gap['gaps'] if datetime.fromisoformat(g['end']).timestamp()>max(started or 0,cutoff-3600)]
                rows.append(result(slug+' luki w indeksie (ostatnia godzina zakończonych segmentów)','WARN' if relevant else 'OK',f'{len(relevant)} luk; brak indeksu nie dowodzi utraty wideo', 'PYTHONPATH=/opt/sunhill-nvr/current/app /usr/bin/python3 -m sunhill_nvr.recording_gaps --date '+day.isoformat()+' --camera '+shlex.quote(slug)))
            except Exception as exc:rows.append(result(slug+' luki w indeksie','UNKNOWN',type(exc).__name__))
        if last and not args.quick:
            try:
                fd,_=files.open_confined(cfg.archive,last[0])
                try:
                    inspection=media.probe(fd,timeout=10)
                    packet=recording_quality.inspect_packets(fd,limit=256,timeout=10)
                finally:os.close(fd)
                video=any(x.get('codec_type')=='video' for x in inspection.get('streams',[]))
                duration=float(inspection.get('format',{}).get('duration',0))
                issues=sum(x['backward_dts']+x['missing_dts']+x['missing_pts'] for x in packet.values())
                rows.append(result(slug+' próbka MP4/PTS/DTS','FAIL' if not video or duration<=0 or not packet else 'WARN' if issues or abs(duration-last[3])>max(2,last[3]*.1) else 'OK',f'ostatni segment; video={video}, kontener={duration:.2f}s, indeks={last[3]}s, problemy pakietów={issues}; próbka do 256 pakietów',COMMAND+' --only cameras --probe-streams'))
            except Exception as exc:rows.append(result(slug+' próbka MP4/PTS/DTS','WARN',type(exc).__name__+'; plik mógł zostać obrócony',command))
        if enabled:
            rows.append(result(slug+' health','UNKNOWN' if not monitor.sample_fresh(hchecked,now,monitor.HEALTH_MAX_AGE) else 'FAIL' if hstate in ('offline','stale','clock_skew') else 'WARN' if hstate=='waiting' else 'OK' if hstate in ('recording','disabled') else 'UNKNOWN',f'stan={hstate}; checked={hchecked}', 'journalctl -u sunhill-health.service -n 100 --no-pager'))
            rows.append(result(slug+' stream','UNKNOWN' if not monitor.sample_fresh(schecked,now,stream_health.max_sample_age(len(cameras))) else 'OK' if sstate=='available' else 'FAIL' if sstate=='unavailable' else 'WARN',f'stan={sstate}; checked={schecked}', 'journalctl -u sunhill-stream-health.service -n 100 --no-pager'))
            if args.probe_streams:
                rows.append(result(slug+' dekodowanie 1 klatki','OK' if stream_health.probe(slug) else 'FAIL','próba lokalnego go2rtc (12 s max)','journalctl -u sunhill-go2rtc.service -n 100 --no-pager'))
            if onvif:rows.append(result(slug+' ONVIF zegar','WARN' if clockerror or (offset is not None and abs(offset)>30) else 'UNKNOWN' if not monitor.sample_fresh(clock,now,clock_service.max_sample_age(len(cameras))) else 'OK',f'checked={clock}, offset={offset}, błąd={bool(clockerror)}','journalctl -u sunhill-clock.service -n 100 --no-pager'))
    for slug,enabled,eopt,estate,echecked,mopt,mstate,mchecked,received,stamp,objects in db_rows(db,"SELECT c.slug,c.enabled,e.enabled,es.state,es.checked_at,m.enabled,ms.state,ms.checked_ms,l.received_ms,l.stamp_ms,JSON_LENGTH(l.objects_json) FROM cameras c LEFT JOIN camera_event_options e ON c.id=e.camera_id LEFT JOIN camera_event_status es ON c.id=es.camera_id LEFT JOIN camera_metadata_options m ON c.id=m.camera_id LEFT JOIN camera_metadata_status ms ON c.id=ms.camera_id LEFT JOIN camera_metadata_latest l ON l.camera_id=c.id ORDER BY c.slug"):
        if enabled and eopt!=0:rows.append(result(slug+' zdarzenia AI','OK' if estate=='active' else 'WARN' if estate else 'UNKNOWN',f'stan={estate}, checked={echecked}'))
        if enabled and mopt!=0:
            age=round((time.time()*1000-received)/1000,2) if received is not None else None
            delay=round((received-stamp)/1000,3) if received is not None and stamp is not None else None
            # Event-driven cameras may legitimately have no recent observation.
            # Report uncertainty, not a confirmed hardware failure.
            level='WARN' if mstate in ('unavailable','error','unsupported') else 'OK' if mstate=='active' and age is not None and -1<=age<=3 else 'UNKNOWN'
            rows.append(result(slug+' metadane AI',level,f'stan={mstate}, checked_ms={mchecked}; ostatnia próbka: wiek={age}s, różnica zegara={delay}s, obiekty={objects}; brak świeżej próbki nie dowodzi awarii',"journalctl -u sunhill-health.service --since '30 minutes ago' --no-pager | grep -F 'Native metadata'"))
    if not args.quick:
        from . import fd_mount,recorder
        try:
            fd=os.open(cfg.staging,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
            try:mount=fd_mount.identity(fd)
            finally:os.close(fd)
            staged={}; skipped=0
            def staging_error(exc):
                nonlocal skipped
                if not isinstance(exc,FileNotFoundError):skipped+=1
            for directory,dirs,names in os.walk(cfg.staging,followlinks=False,onerror=staging_error):
                parent=Path(directory); keep=[]
                for name in dirs:
                    p=parent/name
                    try:
                        fd=os.open(p,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
                        try:fd_mount.require_same(mount,fd)
                        finally:os.close(fd)
                        keep.append(name)
                    except (OSError,fd_mount.MountBoundary):skipped+=1
                dirs[:]=keep
                for name in names:
                    if not name.lower().endswith('.mp4'):continue
                    p=parent/name; parts=p.relative_to(cfg.staging).parts
                    try:
                        recorder.validate_staging_parts(parts);info=p.lstat()
                        if not stat.S_ISREG(info.st_mode):raise ValueError('invalid staging file')
                    except FileNotFoundError:continue
                    except (OSError,ValueError):skipped+=1;continue
                    count,latest,old=staged.get(parts[0],(0,0,0))
                    staged[parts[0]]=(count+1,max(latest,info.st_mtime),old+(now-info.st_mtime>max(segment*2+120,1800)))
            for slug,enabled,mode,*_ in cameras:
                if enabled and mode=='rtsp':
                    count,latest,old=staged.get(slug,(0,0,0)); age=int(now-latest) if latest else None
                    rows.append(result(slug+' staging','WARN' if old else 'OK' if count and age is not None and -30<=age<=stale else 'UNKNOWN',f'pliki={count}; najnowszy wiek={age}s; zaległe={old}; przerwa pomiędzy segmentami jest możliwa'))
            if skipped:rows.append(result('Staging pominięcia','UNKNOWN',f'{skipped} nieodczytanych lub nieprawidłowych ścieżek'))
        except (OSError,RuntimeError):rows.append(result('Staging','UNKNOWN','Nie można bezpiecznie odczytać'))
    if not args.probe_streams:rows.append(result('Aktywna próba RTSP','UNKNOWN','Pominięta; odczytano istniejące pomiary, nie sprawdzono bieżącego obrazu',COMMAND+' --only cameras --probe-streams'))
    return rows


def queues(args,cfg,db):
    from . import index_control, rotation_service
    rows=[]; now=int(time.time()); sqlcmd='mariadb '+shlex.quote(cfg.mariadb.database)
    status=index_control.read(db); state=status.get('state'); age=now-status.get('updated',now) if isinstance(status.get('updated',now),int) else None
    summary={k:status[k] for k in ('state','units_total','units_done','scanned','accepted','failed','skipped','empty_deferred','current_camera','current_day') if k in status}
    errors=status.get('unit_errors') or {}; summary['unit_errors_count']=len(errors) if isinstance(errors,(list,dict)) else '?'
    index_status='FAIL' if state=='error' else 'WARN' if state in ('paused','idle') or summary['unit_errors_count'] or status.get('failed') or status.get('skipped') else 'UNKNOWN' if state not in ('running','queued','done') else 'WARN' if state=='running' and (age is None or age>1800) else 'OK'
    rows.append(result('Indeksator checkpoint',index_status,f'{summary}; wiek={age}s',sqlcmd+' -e '+shlex.quote("SELECT JSON_PRETTY(value) FROM system_settings WHERE `key`='archive_index_status'")))
    for slug,value in sorted((status.get('camera_progress') or {}).items()):
        # Only counters; do not dump arbitrary persisted error strings.
        if isinstance(value,dict):value={k:v for k,v in value.items() if isinstance(v,(int,float,bool))}
        rows.append(result('Postęp '+slug,'OK',str(value)))
    p=cfg.database.parent/'pending-index'
    try:
        count=old=bad=0; oldest=0
        if p.exists():
            if p.is_symlink() or not p.is_dir():raise ValueError('unsafe spool')
            with os.scandir(p) as entries:
                for e in entries:
                    if e.name=='.lock' or e.name.startswith('.pending-'):continue
                    if not re.fullmatch(r'[a-f0-9]{64}\.json',e.name) or not e.is_file(follow_symlinks=False):bad+=1;continue
                    try:age=now-int(e.stat(follow_symlinks=False).st_mtime)
                    except FileNotFoundError:continue
                    count+=1;old+=age>600;oldest=max(oldest,age)
        rows.append(result('Deferred Index','WARN' if old or bad else 'OK',f'{count} markerów; >10 min: {old}; najstarszy {oldest}s; nieprawidłowe: {bad}', 'journalctl -u sunhill-recorder.service -u sunhill-index.service --since "2 hours ago" --no-pager'))
    except (OSError,ValueError):rows.append(result('Deferred Index','UNKNOWN','nie można odczytać kolejki'))
    from . import alarm_retention
    pause=alarm_retention.summary(db)
    critical=scalar(db,"SELECT COUNT(*) FROM system_settings WHERE `key`='rotation:critical'")
    failed=scalar(db,"SELECT COUNT(*) FROM backup_jobs WHERE status IN ('failed','incomplete')")
    rows.append(result('Ochrona alarmowa','FAIL' if critical else 'OK',
                       f"Pauza {pause['remaining_seconds']} s, wznowienie UTC (epoch) {pause['resume_at']}, konflikt miejsca {critical}, zlecenia do sprawdzenia {failed}",
                       'Administracja / Ochrona nagrań'))
    cycle=rotation_service.last_cycle(db)
    minimum,buffer=workers.storage_limits(db,cfg)
    if cycle:
        age=now-cycle.get('updated',0); rate=cycle.get('net_free_bps'); summary={k:cycle[k] for k in ('status','files','protected','alarm_protected','alarm_rescue','busy','active','unindexed','priority_indexed','index_failed','sustained_depletion','seconds_to_emergency') if k in cycle}
        for k in ('before','after','goal','net'):
            if isinstance(cycle.get(k),int):summary[k]=gb(cycle[k])
        if rate is not None:summary['net_free_MB_s']=round(rate/1e6,3)
        free=storage.space_for(cfg.archive).free_for_service
        state='FAIL' if cycle.get('status') in ('blocked','error') or cycle.get('sustained_depletion') else 'WARN' if cycle.get('status') in ('deferred','progress') or (free<minimum and age>180) else 'OK' if cycle.get('status') in ('complete','idle') else 'UNKNOWN'
        rows.append(result('Rotacja ostatni cykl',state,f'{summary}; wiek={age}s; minimum {gb(minimum)}, cel {gb(minimum+buffer)}','journalctl -u sunhill-retention.service --since "2 hours ago" --no-pager'))
    else:rows.append(result('Rotacja ostatni cykl','UNKNOWN','Brak statusu cyklu (może nie być jeszcze potrzebna)','journalctl -u sunhill-retention.service -n 100 --no-pager'))
    for name,prefix in [('Retencja metadanych','rotation-metadata:'),('Backup kolejka','backup-queue:'),('Eksport rezerwacje','export-source:')]:
        count=scalar(db,'SELECT COUNT(*) FROM system_settings WHERE `key`>=? AND `key`<?',(prefix,prefix+'~'))
        rows.append(result(name,'WARN' if name=='Retencja metadanych' and count else 'OK',f'{count} wpisów (oczekujące nie oznaczają błędu)',detail_cmd(args,'queues')))
    due=scalar(db,"SELECT COUNT(*) FROM system_settings WHERE `key` >= 'rotation-metadata:' AND `key` < ?",('rotation-metadata:'+f'{max(0,now-3600):020d}'+':~',))
    rows.append(result('Retencja metadanych zaległa','WARN' if due else 'OK',f'{due} intentów z terminem ponad godzinę temu'))
    for table in ('backup_jobs','export_jobs','backup_segments','rotation_preview_jobs','pending_notifications'):
        col='state' if table in ('backup_segments','pending_notifications') else 'status'
        counts=dict(db_rows(db,f'SELECT {col},COUNT(*) FROM {table} GROUP BY {col}'))
        bad=sum(v for k,v in counts.items() if k in ('failed','error','retrying','incomplete','backup_incomplete'))
        rows.append(result(table,'WARN' if bad else 'OK',str(counts),'journalctl -u sunhill-'+('backup' if table.startswith('backup') else 'export' if table.startswith('export') else 'health' if table=='pending_notifications' else 'retention-preview')+'.service -n 100 --no-pager'))
    extra={
      'Backup przeterminowany':("SELECT COUNT(*) FROM backup_jobs WHERE status IN ('queued','running','retrying','waiting') AND expires<=?",(now,)),
      'Eksport wygasła dzierżawa':("SELECT COUNT(*) FROM export_jobs WHERE status='running' AND (lease_until IS NULL OR lease_until<=?)",(now,)),
      'Eksport osierocone rezerwacje':("SELECT COUNT(*) FROM system_settings s LEFT JOIN export_jobs j ON j.id=CAST(s.value AS UNSIGNED) WHERE s.`key`>='export-source:' AND s.`key`<'export-source:~' AND (j.id IS NULL OR j.status NOT IN ('queued','running'))",()),
      'HA zaległe powiadomienia':('SELECT COUNT(*) FROM pending_notifications WHERE attempts>0 OR created_at<?',(now-600,)),
    }
    for title,(sql,params) in extra.items():
        count=scalar(db,sql,params);rows.append(result(title,'WARN' if count else 'OK',str(count),detail_cmd(args,'queues')))
    rows.append(result('Pliki chronione','OK',f'{scalar(db,"SELECT COUNT(*) FROM protected_files")} rezerwacji ręcznych'))
    from .files import open_confined
    missing=0; invalid=0; total=0
    for (path,) in db.execute('SELECT relative_path FROM protected_files'):
        total+=1
        try:fd,_=open_confined(cfg.archive,path);os.close(fd)
        except FileNotFoundError:missing+=1
        except (OSError,ValueError,RuntimeError):invalid+=1
    rows.append(result('Chronione pliki na dysku','WARN' if missing or invalid else 'OK',f'{total} sprawdzonych, brak={missing}, nieprawidłowe={invalid}'))
    missing=invalid=total=0
    for jid,name in db.execute("SELECT id,result_name FROM export_jobs WHERE status='done'"):
        total+=1
        if not isinstance(name,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}\.mp4',name):invalid+=1;continue
        try:
            if cfg.exports.is_symlink():raise ValueError('unsafe exports root')
            info=(cfg.exports/name).lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_size<=0:invalid+=1
        except FileNotFoundError:missing+=1
        except (OSError,ValueError):invalid+=1
    rows.append(result('Wyniki ukończonych eksportów','WARN' if missing or invalid else 'OK',f'{total} sprawdzonych, brak={missing}, nieprawidłowe={invalid}'))
    rows.append(result('Zdalny backup / HA end-to-end','SKIP','Odczyt stanów, manifestów i sum w bazie; bez logowania do serwera backupu, wysyłki HA i testowego zapisu'))
    enabled=db.execute("SELECT value FROM system_settings WHERE `key`='ha_enabled'").fetchone()
    if not enabled or enabled[0]!='1':rows.append(result('Home Assistant','SKIP','integracja wyłączona lub nieskonfigurowana'))
    else:
        ha=db.execute("SELECT state,changed_at FROM system_health WHERE name='ha_delivery'").fetchone()
        rows.append(result('Home Assistant dostarczanie','UNKNOWN' if not ha else 'OK' if ha[0]=='ha_delivery_ok' else 'WARN',f'ostatni zapisany stan={ha}; bez wysyłania powiadomienia testowego','journalctl -u sunhill-health.service -n 100 --no-pager'))
    for name,state,checked in db_rows(db,'SELECT name,state,checked_at FROM service_health ORDER BY name'):
        rows.append(result('Health usługi '+name,'UNKNOWN' if not monitor.sample_fresh(checked,now,monitor.HEALTH_MAX_AGE) else 'OK' if state=='active' else 'FAIL' if state=='inactive' else 'UNKNOWN',f'{state}; checked={checked}'))
    for name,state,changed in db_rows(db,'SELECT name,state,changed_at FROM system_health ORDER BY name'):
        rows.append(result('System health '+name,'WARN' if any(x in state for x in ('error','blocked','offline','unavailable','failed','skew')) else 'UNKNOWN' if 'unknown' in state else 'OK',f'{state}; zmiana={changed}'))
    return rows


def archive_checks(args,cfg,db):
    from . import index_verify
    if args.quick:return [result('Pełna zgodność archiwum','UNKNOWN','Pominięta przez --quick; nie potwierdzono kompletności',detail_cmd(args,'archive'))]
    if args.camera and not db.execute('SELECT 1 FROM cameras WHERE slug=?',(args.camera,)).fetchone():return [result('Kamera','FAIL','Nieznana kamera')]
    guard=workers.storage_guard(db,cfg.archive)
    verify=index_verify.verify(cfg,db,camera=args.camera,sample_limit=8)
    rows=[]; configured={r[0] for r in db_rows(db,'SELECT slug FROM cameras')}; counts=verify['cameras']
    for slug in sorted((configured|set(counts)) if not args.camera else {args.camera}):
        c=counts.get(slug,{}); physical=c.get('physical',0); indexed=c.get('indexed_rows',0); matched=c.get('matched',0)
        bad=sum(c.get(k,0) for k in ('unindexed_or_changed','invalid','index_missing_file','index_unverifiable_file'))
        race=c.get('vanished_during_scan',0)
        state='WARN' if bad or race or slug not in configured or physical!=indexed or matched!=physical else 'OK'
        sample='; '.join(x['reason']+': '+x['path'] for x in c.get('samples',[]))
        rows.append(result(slug+' dysk vs MariaDB',state,f'pliki={physical}, indeks={indexed}, zgodne={matched}, brak/zmiana={c.get("unindexed_or_changed",0)}, rekord bez pliku={c.get("index_missing_file",0)}, nieprawidłowe={c.get("invalid",0)+c.get("index_unverifiable_file",0)}, zmiana podczas skanu={race}; próbki: {sample}',detail_cmd(args,'archive')+' --camera '+shlex.quote(slug)))
    # Existing verifier intentionally only checks canonical day directories.
    # Inspect the directory layout separately, without following symbolic links
    # or descending nested mounts. Count malformed layouts as uncertainty.
    from . import fd_mount, rotation
    root=cfg.archive; fd=os.open(root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:root_mount=fd_mount.identity(fd)
    finally:os.close(fd)
    odd=links=mounts=empty=unreadable=0; examples=[]
    def failure(exc):
        nonlocal unreadable
        if not isinstance(exc,FileNotFoundError):unreadable+=1
    for current,dirs,files in os.walk(root,followlinks=False,onerror=failure):
        current=Path(current); parts=current.relative_to(root).parts
        if args.camera and parts and parts[0]!=args.camera:dirs[:]=[];continue
        keep=[]
        for name in dirs:
            child=current/name
            if args.camera and not parts and name!=args.camera:continue
            try:
                if child.is_symlink():links+=1;continue
                fd=os.open(child,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
                try:fd_mount.require_same(root_mount,fd)
                finally:os.close(fd)
                keep.append(name)
            except fd_mount.MountBoundary:mounts+=1
            except FileNotFoundError:continue
            except OSError:unreadable+=1
        dirs[:]=keep
        if len(parts)>=2 and not dirs and not files:empty+=1
        for name in files:
            if not name.lower().endswith('.mp4'):continue
            try:
                import datetime
                valid=len(parts)==4 and bool(rotation.CAMERA.fullmatch(parts[0])) and bool(rotation.VIDEO.fullmatch(name)) and all(len(v)==n and v.isascii() and v.isdigit() for v,n in zip(parts[1:],(4,2,2)))
                if valid:datetime.date(*map(int,parts[1:]))
            except ValueError:valid=False
            if not valid or (current/name).is_symlink():
                odd+=1
                if len(examples)<5:examples.append(str((current/name).relative_to(root)))
    if not guard():raise RuntimeError('archive changed during verification')
    rows.append(result('Układ archiwum','WARN' if odd or links or mounts or empty or unreadable else 'OK',f'MP4 poza układem={odd}, symlinki katalogów={links}, obce mounty={mounts}, puste podkatalogi={empty}, błędy odczytu={unreadable}; {examples}',detail_cmd(args,'archive')))
    rows.append(result('Zakres dowodu','OK','Live scan, bez zatrzymywania nagrań. Pliki <30 s pominięte; możliwe wyścigi rotacji. Nie dekoduje każdego MP4.'))
    return rows


DB_SECTIONS={'database':database_checks,'storage':storage_checks,'cameras':cameras,'queues':queues,'archive':archive_checks}


def section(args,name):
    if name=='logs':return logs(args,None)
    if name=='host':
        rows=host(args,None)
        try:config.load(args.config);rows.append(result('Konfiguracja','OK','Walidacja struktury i ścieżek (bez drukowania wartości poufnych)'))
        except Exception as exc:rows.append(result('Konfiguracja','FAIL','Nieprawidłowa lub niedostępna: '+type(exc).__name__))
        return rows
    cfg=config.load(args.config)
    if name not in DB_SECTIONS:return globals()[name](args,cfg)
    try:db=database.open_readonly(database.target(cfg))
    except Exception as exc:return [result(name,'FAIL' if name=='database' else 'UNKNOWN','Nie można otworzyć sesji read-only: '+type(exc).__name__, 'systemctl status mariadb.service --no-pager')]
    with contextlib.closing(db):return DB_SECTIONS[name](args,cfg,db)


def overall(rows):
    return max((LEVEL[r['status']] for r in rows),default=1)


def main(argv=None):
    sys.dont_write_bytecode=True
    os.environ['PYTHONDONTWRITEBYTECODE']='1'
    parser=argparse.ArgumentParser(description='Sunhill NVR: diagnostyka tylko do odczytu, bez napraw i zmian konfiguracji.')
    parser.add_argument('--config',type=Path,default=Path('/opt/sunhill-nvr/config/config.json'))
    parser.add_argument('--hours',type=int,default=24,help='okno logów, 1-168 h')
    parser.add_argument('--timeout',type=int,default=900,help='limit czasu każdej sekcji w sekundach')
    parser.add_argument('--archive-timeout',type=int,default=3600,help='limit pełnego skanu archiwum w sekundach')
    parser.add_argument('--deep-db',action='store_true',help='dodatkowy pełny odczyt JSON historii AI')
    parser.add_argument('--quick',action='store_true',help='bez pełnego skanu archiwum (wynik niepełny)')
    parser.add_argument('--probe-streams',action=argparse.BooleanOptionalAction,default=None,help='odczytaj po jednej klatce RTSP (domyślnie tak, z wyjątkiem --quick)')
    parser.add_argument('--only',choices=SECTIONS,help='tylko wybrana sekcja')
    parser.add_argument('--camera',help='ograniczenie sekcji archive do jednej kamery')
    parser.add_argument('--json',action='store_true',help='raport JSON')
    parser.add_argument('--child',choices=SECTIONS,help=argparse.SUPPRESS)
    args=parser.parse_args(argv)
    if not 1<=args.hours<=168 or not 1<=args.timeout<=3600 or not 1<=args.archive_timeout<=86400:parser.error('nieprawidłowe limity')
    if args.camera and not (args.only=='archive' or args.child):parser.error('--camera wymaga --only archive')
    if args.camera and not re.fullmatch(r'[A-Za-z0-9_-]{1,64}',args.camera):parser.error('nieprawidłowy identyfikator kamery')
    if args.probe_streams is None:args.probe_streams=not args.quick
    if args.child:
        try:rows=section(args,args.child)
        except Exception as exc:rows=[result(args.child,'UNKNOWN','Nie ukończono sekcji: '+type(exc).__name__,detail_cmd(args,args.child))]
        print(json.dumps(rows,ensure_ascii=False,allow_nan=False));return 0
    rows=[]; names=[args.only] if args.only else SECTIONS
    if argv is None:
        try:os.nice(10)
        except OSError:pass
    if not args.json:print(f'Sunhill NVR {__version__} - diagnostyka read-only; logi {args.hours} h',flush=True)
    for name in names:
        if not args.json:print(f'\n=== {name.upper()} === (limit {args.archive_timeout if name=="archive" else args.timeout}s)',flush=True)
        cmd=[sys.executable,'-m','sunhill_nvr.system_audit','--child',name,'--config',str(args.config),'--hours',str(args.hours),'--timeout',str(args.timeout),'--archive-timeout',str(args.archive_timeout)]
        if args.quick:cmd.append('--quick')
        if args.deep_db:cmd.append('--deep-db')
        cmd.append('--probe-streams' if args.probe_streams else '--no-probe-streams')
        if args.camera:cmd+=['--camera',args.camera]
        try:
            p=run(cmd,args.archive_timeout if name=='archive' else args.timeout)
            if p.returncode:raise RuntimeError('child failed')
            batch=json.loads(p.stdout)
            if not isinstance(batch,list) or not batch or any(not isinstance(r,dict) or r.get('status') not in LEVEL or not {'name','detail'}<=set(r) for r in batch):raise ValueError('invalid report')
        except (OSError,ValueError,RuntimeError,subprocess.TimeoutExpired):batch=[result(name,'UNKNOWN','Limit czasu / błąd sekcji; nie potwierdzono poprawności',detail_cmd(args,name))]
        rows.extend(batch)
        if not args.json:
            for row in batch:
                print(f'[{row["status"]}] {row["name"]}: {row["detail"]}',flush=True)
                if LEVEL[row['status']]:print('  Szczegóły: '+(row.get('command') or detail_cmd(args,name)),flush=True)
    counts=dict(Counter(r['status'] for r in rows)); code=overall(rows)
    if args.json:print(json.dumps({'version':__version__,'exit_code':code,'summary':counts,'checks':rows},ensure_ascii=False,indent=2))
    else:print('\nWYNIK: '+('OK' if code==0 else 'PROBLEM / NIEPELNA WERYFIKACJA' if code==1 else 'AWARIA')+'; '+str(counts),flush=True)
    return code


if __name__=='__main__':sys.exit(main())
