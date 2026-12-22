"""Indexed event reads; interval coverage is computed on narrow candidate rows.

The legacy SQL remains a reference for equivalence tests, not a web query.
Candidates include the whole day (also intervals crossing its beginning):
applying the cursor before coverage would expose hidden duplicates.
"""
from collections import deque
from itertools import groupby

NATIVE = {'reolink': 0, 'onvif-events': 1, 'camera-object': 2}


def visible(rows, maxima=None):
    """Rows: id, camera_id, start, end, last_seen, type, source.

    Input sorted by (start, id). For each camera/type/source retain the
    maximum endpoint of all and open intervals, including earlier starts.
    Equal-start groups must be incorporated before deciding visibility.
    """
    if maxima is None:
        maxima = {}
    for _, group in groupby(rows, key=lambda row: row[2]):
        same = list(group)
        through = {}
        for row in same:
            _, cid, start, end, last, kind, source = row
            if source not in NATIVE:
                continue
            key = cid, kind
            i = NATIVE[source]
            current = through.setdefault(key, [None] * 6)
            bound = end if end is not None else last if last is not None else start
            for j in (2*i, 2*i+1) if end is None else (2*i,):
                if current[j] is None or bound > current[j]:
                    current[j] = bound
        for row in same:
            _, cid, start, end, last, kind, source = row
            if source not in NATIVE:
                yield row
                continue
            key = cid, kind
            before = maxima.get(key, (None,) * 6)
            current = through[key]
            bound = end if end is not None else last if last is not None else start
            rank = NATIVE[source]
            hidden = False
            for i in range(3):
                if i == rank:
                    continue
                if end is not None:
                    # Open interval wins over a closed one even at equal bounds.
                    if any(v is not None and v >= bound for v in (before[2*i+1], current[2*i+1])):
                        hidden = True
                        break
                j = 2*i + int(end is None)
                prior, equal = before[j], current[j]
                if (prior is not None and prior >= bound) or (equal is not None and (equal > bound or (equal == bound and i < rank))):
                    hidden = True
                    break
            if not hidden:
                yield row
        for key, current in through.items():
            previous = maxima.setdefault(key, [None] * 6)
            for i, v in enumerate(current):
                if v is not None and (previous[i] is None or v > previous[i]):
                    previous[i] = v


def select_page(rows, cursor, limit, descending=False, maxima=None):
    """Keyset pagination after coverage; never limit candidate evidence first."""
    selected = deque(maxlen=limit) if descending else []
    for row in visible(rows, maxima):
        key = row[2], row[0]
        if cursor is not None and (key >= cursor if descending else key <= cursor):
            continue
        selected.append(row[0])
        if not descending and len(selected) == limit:
            break
    return list(reversed(selected)) if descending else selected


def _windows(db, base, clause, params, first, last, cursor, descending, size):
    """Read disjoint ranges in display order. Never split an equal-start group.

    MariaDB uses buffered cursors. Limit each read, including the ascending
    archive path, and continue by time only after closing the whole second.
    """
    ranges=[('e.started_at<? AND e.interval_end>=?',(first,first)),
            ('e.started_at>=? AND e.started_at<?',(first,last))]
    if descending:ranges.reverse()
    direction='DESC' if descending else 'ASC'
    order=f' ORDER BY e.started_at {direction},e.id {direction}'
    for condition,bounds in ranges:
        if cursor is not None:
            condition+=' AND e.started_at<=?' if descending else ' AND e.started_at>=?'
            bounds+= (cursor[0],)
        sql=base+condition+' AND '+clause
        args=(*bounds,*params)
        edge=None
        while True:
            extra='' if edge is None else (' AND e.started_at<?' if descending else ' AND e.started_at>?')
            values=args if edge is None else (*args,edge)
            rows=db.execute(sql+extra+order+' LIMIT ?',(*values,size+1)).fetchall()
            if len(rows)<=size:
                if rows:yield rows
                break
            boundary=rows[-1][2]
            # The extra row may belong to a group cut by the LIMIT. Defer
            # that group. A single oversized second must be read in full.
            while rows and rows[-1][2]==boundary:rows.pop()
            if not rows:
                rows=db.execute(sql+' AND e.started_at=?'+order,(*args,boundary)).fetchall()
            edge=rows[-1][2]
            yield rows


def _prefix(db, clause, params, first, edge, minimum=None):
    """Earlier starts can only hide native rows by covering their endpoints."""
    if minimum is not None and minimum>=first:
        # Even pre-midnight starts covering this window necessarily cross
        # midnight. Use the existing interval_end index where selective.
        ranges=[('e.started_at<? AND e.interval_end>=?',(edge,minimum))]
    else:
        # Keep independent, indexable ranges for ascending cursors and
        # inverted legacy intervals. Never scan an OR over the full history.
        ranges=[('e.started_at<? AND e.interval_end>=?',(min(first,edge),first))]
        if edge>first:
            ranges.append(('e.started_at>=? AND e.started_at<?',(first,edge)))
    maxima={}
    for condition,args in ranges:
        query=('SELECT e.camera_id,e.event_type,e.source,MAX(e.interval_end),'
               'MAX(CASE WHEN e.ended_at IS NULL THEN e.interval_end END) FROM event_markers e WHERE '
               +condition+' AND '+clause+" AND e.source IN ('reolink','onvif-events','camera-object')"
               +' GROUP BY e.camera_id,e.event_type,e.source')
        for camera,kind,source,all_end,open_end in db.execute(query,(*args,*params)):
            values=maxima.setdefault((camera,kind),[None]*6)
            i=2*NATIVE[source]
            for j,bound in ((i,all_end),(i+1,open_end)):
                if bound is not None and (values[j] is None or bound>values[j]):
                    values[j]=bound
    return maxima


def page(db, first, last, user, *, cid=None, kind='', cursor=None, limit=201, descending=False):
    """Keep candidate and payload reads in one short, nonlocking MVCC snapshot."""
    scope = ["e.event_type NOT IN ('package','line_cross','intrusion','abandoned')",
             "e.source NOT IN ('nvr-motion','nvr-tamper','nvr-plate')", "e.source NOT LIKE 'local-rule:%'"]
    params = []
    if cid is not None:
        scope.append('e.camera_id=?'); params.append(cid)
    if kind:
        scope.append('e.event_type=?'); params.append(kind)
    if user[2] != 'admin':
        scope.append('EXISTS(SELECT 1 FROM camera_permissions p WHERE p.user_id=? AND p.camera_id=e.camera_id)')
        params.append(user[0])
    clause = ' AND '.join(scope)
    base = 'SELECT e.id,e.camera_id,e.started_at,e.ended_at,e.last_seen,e.event_type,e.source FROM event_markers e WHERE '
    db.begin_snapshot()
    try:
        windows=_windows(db,base,clause,params,first,last,cursor,descending,max(256,min(limit+1,10002)))
        if descending:
            ids=[]
            for rows in windows:
                edge=rows[-1][2]
                minimum=min((r[3] if r[3] is not None else r[4] if r[4] is not None else r[2]
                             for r in rows if r[6] in NATIVE),default=None)
                maxima={} if minimum is None else _prefix(db,clause,params,first,edge,minimum)
                ids.extend(select_page(reversed(rows),cursor,limit-len(ids),True,maxima))
                if len(ids)>=limit:break
        else:
            maxima={} if cursor is None else _prefix(db,clause,params,first,cursor[0])
            ids=select_page((row for batch in windows for row in batch),cursor,limit,False,maxima)
        payload = {}
        for offset in range(0,len(ids),512):
            batch = ids[offset:offset+512]
            query = 'SELECT e.id,e.started_at,e.event_type,e.ended_at,e.source,e.zone,e.box_json,c.id,c.name FROM event_markers e JOIN cameras c ON c.id=e.camera_id WHERE e.id IN ('+','.join('?' for _ in batch)+')'
            for row in db.execute(query, tuple(batch)):
                payload[row[0]] = row
        return [payload[i] for i in ids]
    finally:
        db.rollback()
