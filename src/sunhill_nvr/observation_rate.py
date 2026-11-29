"""Bound native metadata publication without dropping semantic transitions."""


def signature(objects):
    # Position/confidence jitter does not bypass the rate limit. IDs from
    # Baichuan are observation-local; do not infer tracking or identity.
    return frozenset((o.get('id'),o.get('kind'),o.get('plate_number'),
                      o.get('identity'),o.get('label'),o.get('tracked')) for o in objects)


class ObservationRate:
    """5 Hz active / 1 Hz idle, immediate changes of object signature."""
    def __init__(self):
        self.last=None;self.active=None;self.signature=None

    def due(self,now,objects):
        active=bool(objects);current=signature(objects)
        if self.last is not None and self.active==active and self.signature==current and now-self.last<(.2 if active else 1):return False
        self.last=now;self.active=active;self.signature=current
        return True
