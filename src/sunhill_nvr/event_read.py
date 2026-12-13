"""Indexed event reads; interval coverage is computed on narrow candidate rows.

The legacy SQL remains a reference for equivalence tests, not a web query.
Candidates include the whole day (also intervals crossing its beginning):
applying the cursor before coverage would expose hidden duplicates.
"""
from collections import deque
from itertools import groupby
from heapq import merge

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
    order = ' ORDER BY e.started_at,e.id'
    db.begin_snapshot()
    try:
        maxima = {}
        low, high = first, last
        crossing_range = 'e.started_at<? AND e.interval_end>=?'
        crossing_params = (first,first)
        if cursor is not None:
            boundary = cursor[0]
            if descending:
                # Later starts cannot cover an earlier candidate.
                high = min(last,boundary+1)
                crossing_range += ' AND e.started_at<=?'
                crossing_params += (boundary,)
            else:
                # Earlier starts can cover new candidates. Carry only their
                # grouped endpoints, not all prior rows, into the next page.
                native = " AND e.source IN ('reolink','onvif-events','camera-object')"
                aggregate = ('SELECT e.camera_id,e.event_type,e.source,MAX(e.interval_end),'
                             'MAX(CASE WHEN e.ended_at IS NULL THEN e.interval_end END) FROM event_markers e WHERE ')
                groups = ' GROUP BY e.camera_id,e.event_type,e.source'
                for condition,args in (('e.started_at>=? AND e.started_at<?',(first,min(last,boundary))),
                                       ('e.started_at<? AND e.interval_end>=?',(min(first,boundary),first))):
                    for camera,typ,source,all_end,open_end in db.execute(aggregate+condition+' AND '+clause+native+groups,(*args,*params)):
                        current=maxima.setdefault((camera,typ),[None]*6)
                        i=NATIVE[source]*2
                        for index,end in ((i,all_end),(i+1,open_end)):
                            if end is not None and (current[index] is None or end>current[index]):
                                current[index]=end
                low = max(first,boundary)
                crossing_range += ' AND e.started_at>=?'
                crossing_params += (boundary,)
        inside = db.execute(base+'e.started_at>=? AND e.started_at<? AND '+clause+order, (low,high,*params))
        try:
            crossing = db.execute(base+crossing_range+' AND '+clause+order, (*crossing_params,*params))
            try:
                ids = select_page(merge(crossing, inside, key=lambda r:(r[2],r[0])), cursor, limit, descending, maxima)
            finally:
                crossing.close()
        finally:
            inside.close()
        payload = {}
        for offset in range(0,len(ids),512):
            batch = ids[offset:offset+512]
            query = 'SELECT e.id,e.started_at,e.event_type,e.ended_at,e.source,e.zone,e.box_json,c.id,c.name FROM event_markers e JOIN cameras c ON c.id=e.camera_id WHERE e.id IN ('+','.join('?' for _ in batch)+')'
            for row in db.execute(query, tuple(batch)):
                payload[row[0]] = row
        return [payload[i] for i in ids]
    finally:
        db.rollback()
