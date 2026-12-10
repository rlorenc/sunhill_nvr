"""Persist positive native capability evidence for the exact camera configuration."""
import hashlib
import json
from . import sql_dialect as sql

def key(db,cid):
    row=db.execute('SELECT main_url,sub_url,onvif_url,onvif_username,onvif_password,onvif_auth FROM camera_details WHERE camera_id=?',(cid,)).fetchone()
    return hashlib.sha256(json.dumps(row,separators=(',',':')).encode()).hexdigest() if row else None

def record(db,cid,kinds,*,fingerprint=None):
    # Called under the writer transaction. Once capability evidence is known,
    # don't send repeated DELETE/INSERT statements on every observation.
    fingerprint=key(db,cid) if fingerprint is None else fingerprint
    if not fingerprint:return
    wanted=set(kinds)
    rows=db.execute('SELECT fingerprint,kind FROM camera_native_capabilities WHERE camera_id=?',(cid,)).fetchall()
    if any(f!=fingerprint for f,_ in rows):
        db.execute('DELETE FROM camera_native_capabilities WHERE camera_id=? AND fingerprint<>?',(cid,fingerprint))
    missing=wanted-{k for f,k in rows if f==fingerprint}
    if missing:
        for k in sorted(missing):
            sql.insert_once(db,'camera_native_capabilities',('camera_id','fingerprint','kind'),('camera_id','fingerprint','kind'),(cid,fingerprint,k))

def supported(db,cid):
    fingerprint=key(db,cid)
    if not fingerprint:return set()
    return {r[0] for r in db.execute('SELECT kind FROM camera_native_capabilities WHERE camera_id=? AND fingerprint=?',(cid,fingerprint))}
