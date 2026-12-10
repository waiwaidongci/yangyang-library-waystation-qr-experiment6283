"""Stable card-title experiment grouping, companion contamination graph,
and seat-constrained venue read-back for the travelling reading station.

The operational story encoded here:

* The station only re-titles the two card kinds (``text`` 文字组 and ``qr``
  扫码组).  A reader's arm is fixed at their first card issue and never depends
  on the title revision, so collecting a re-titled card returns the original
  group's card.
* Late companion records can tie several households together.  Companion links
  and same-venue card pass-around events form one connectivity graph.  Every
  member of a component that contains a reader who has seen both card kinds
  is withdrawn from the comparison ("整拨人退出比较").
* Actual arrival read-back is the sampling basis.  Contamination follows the
  person (and their whole component), even when the reader is moved to the
  backup venue.
* Seats and retained readers obey exact conservation: every retained reader
  occupies exactly one seat, adding one seat retains at most/exactly one more
  reader at the binding margin, and removing one seat drops one reader.
* The session opens only when the deterministic plan can retain at least the
  configured half (default 50%) of the actual arrivals.

The module is deliberately split into pure graph/planning helpers (usable
directly by tests and other entry points) and ``(db, data)`` action handlers
wired into :mod:`service.domain.workflow`.
"""
from hashlib import blake2s
import json
import unicodedata

from ..codec import encode, payload_hash
from ..errors import ServiceError
from .editions import identifier, integer

TEXT = "text"
QR = "qr"
ARMS = (TEXT, QR)

ORIGINAL = "original"
BACKUP = "backup"
VENUE_KINDS = (ORIGINAL, BACKUP)

DEFAULT_GATE_BP = 5000
DEFAULT_QR_SHARE_BP = 5000
STABLE_SALT = "yangyang-reading-card-title-trial-v1"

_ARM_ALIASES = {
    "text": TEXT, "txt": TEXT, "plain": TEXT, "baseline": TEXT,
    "control": TEXT, "textgroup": TEXT, "textcard": TEXT,
    "文字": TEXT, "文字组": TEXT, "文字牌": TEXT, "文字标题": TEXT,
    "qr": QR, "scan": QR, "qrcode": QR, "scanhere": QR, "qrgroup": QR,
    "qrcard": QR, "scan group": QR, "扫码": QR, "扫码组": QR,
    "扫码牌": QR, "二维码": QR, "扫码提示": QR,
}
_KIND_ALIASES = {
    "original": ORIGINAL, "main": ORIGINAL, "primary": ORIGINAL,
    "home": ORIGINAL, "station": ORIGINAL, "原场": ORIGINAL, "主场": ORIGINAL,
    "backup": BACKUP, "overflow": BACKUP, "secondary": BACKUP,
    "spare": BACKUP, "备用场": BACKUP, "备场": BACKUP, " overflow": BACKUP,
}


# ---------------------------------------------------------------------------
# Input normalization
# ---------------------------------------------------------------------------

def short_text(value, label, limit=120):
    if not isinstance(value, str):
        raise ValueError(f"{label} must be text")
    clean = " ".join(unicodedata.normalize("NFKC", value).strip().split())
    if not 1 <= len(clean) <= limit:
        raise ValueError(f"{label} must contain 1–{limit} characters")
    return clean


def title_text(value, label="title"):
    return short_text(value, label, 120)


def optional_identifier(value, label):
    if value is None:
        return None
    return identifier(value, label)


READER_KEYS = ("reader", "reader_id", "person", "person_id", "user", "user_id", "subject")
VENUE_KEYS = ("venue", "venue_id", "hall", "site")


def reader_field(data):
    for key in READER_KEYS:
        if data.get(key) is not None:
            return identifier(data[key], "reader")
    raise ValueError("reader must be a lowercase identifier")


def venue_field(data):
    for key in VENUE_KEYS:
        if data.get(key) is not None:
            return identifier(data[key], "venue")
    return None


def normalize_arm(value):
    """Canonicalize the two experiment arms, accepting Chinese operators."""
    if isinstance(value, bool) or not isinstance(value, str):
        raise ValueError("arm must be 'text' or 'qr'")
    stripped = unicodedata.normalize("NFKC", value).strip()
    if stripped in ARMS:
        return stripped
    key = "".join(stripped.casefold().split()).replace("-", "").replace("_", "")
    if key in _ARM_ALIASES:
        return _ARM_ALIASES[key]
    raise ValueError(f"unknown card group {value!r}; expected text or qr")


def normalize_venue_kind(value):
    if value is None:
        return ORIGINAL
    if not isinstance(value, str):
        raise ValueError("venue kind must be original or backup")
    key = "".join(unicodedata.normalize("NFKC", value).strip().casefold().split())
    key = key.replace("-", "").replace("_", "")
    if key in _KIND_ALIASES:
        return _KIND_ALIASES[key]
    raise ValueError("venue kind must be 'original' (原场) or 'backup' (备用场)")


def parse_venues(raw):
    if raw is None:
        return []
    if not isinstance(raw, list) or not 1 <= len(raw) <= 30:
        raise ValueError("venues must contain 1–30 venue objects")
    venues = []
    seen = set()
    for position, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            raise ValueError(f"venue {position} must be an object")
        venue = None
        for key in ("venue", "venue_id", "id", "hall", "site"):
            if item.get(key) is not None:
                venue = identifier(item[key], "venue")
                break
        if venue is None:
            raise ValueError(f"venue {position} needs a venue identifier")
        if venue in seen:
            raise ValueError(f"duplicate venue {venue}")
        seen.add(venue)
        seats = None
        for key in ("seats", "seat_count", "seats_available", "capacity"):
            if item.get(key) is not None:
                seats = integer(item[key], "seats", 0, 10_000)
                break
        if seats is None:
            raise ValueError(f"venue {venue} needs a seat count")
        kind = normalize_venue_kind(item.get("kind", item.get("role", item.get("type"))))
        venues.append({"venue": venue, "kind": kind, "seats": seats})
    return venues


def parse_members(data):
    """Normalize the member list of a companion record.

    Accepts ``members`` as strings or ``{reader, family|household}`` objects,
    plus the flat ``readers`` + ``families`` shapes used by operator feeds.
    """
    raw = data.get("members")
    family_map = data.get("families")
    if family_map is not None and not isinstance(family_map, dict):
        raise ValueError("families must be an object mapping reader to household")
    members = []
    seen = set()

    def add(reader, family):
        reader = identifier(reader, "reader")
        if reader in seen:
            return
        seen.add(reader)
        if family is not None:
            family = identifier(family, "family")
        elif isinstance(family_map, dict) and reader in family_map:
            family = identifier(family_map[reader], "family")
        members.append({"reader": reader, "family": family})

    if raw is not None:
        if not isinstance(raw, list) or not 1 <= len(raw) <= 500:
            raise ValueError("members must contain 1–500 entries")
        for item in raw:
            if isinstance(item, str):
                add(item, None)
            elif isinstance(item, dict):
                reader = item.get("reader", item.get("id"))
                family = item.get("family", item.get("household"))
                add(reader, family)
            else:
                raise ValueError("each companion member must be a string or object")
    readers = data.get("readers")
    if readers is not None:
        if not isinstance(readers, list) or not 1 <= len(readers) <= 500:
            raise ValueError("readers must contain 1–500 identifiers")
        for reader in readers:
            add(reader, None)
    if not members:
        raise ValueError("companion record needs members or readers")
    return members


# ---------------------------------------------------------------------------
# Pure stable assignment and connectivity
# ---------------------------------------------------------------------------

def stable_arm(scope, reader, qr_share_bp=DEFAULT_QR_SHARE_BP, salt=STABLE_SALT):
    """Deterministic arm from stable identities only.

    The title revision / edition head is deliberately absent: re-titling a
    card must never move a reader between groups.
    """
    qr_share_bp = integer(qr_share_bp, "qr_share_bp", 0, 10_000)
    digest = blake2s(f"{salt}|{scope}|{reader}".encode("utf-8"), digest_size=8).digest()
    bucket = int.from_bytes(digest, "big") % 10_000
    return QR if bucket < qr_share_bp else TEXT


class UnionFind:
    """Small iterative union-find used by the contamination graph."""

    def __init__(self, nodes=()):
        self.parent = {}
        self.size = {}
        for node in nodes:
            self.add(node)

    def add(self, node):
        if node not in self.parent:
            self.parent[node] = node
            self.size[node] = 1
        return node

    def find(self, node):
        self.add(node)
        root = node
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[node] != node:
            nxt = self.parent[node]
            self.parent[node] = root
            node = nxt
        return root

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return ra
        if self.size[ra] < self.size[rb]:
            ra, rb = rb, ra
        self.parent[rb] = ra
        self.size[ra] += self.size[rb]
        return ra

    def groups(self):
        groups = {}
        for node in self.parent:
            root = self.find(node)
            groups.setdefault(root, []).append(node)
        return {root: sorted(members) for root, members in groups.items()}


def build_components(nodes, edges, own_arms=None):
    """Build connected components and per-reader seen card variants.

    ``edges`` are mappings with ``a``/``b`` and optional ``kind``/``variant``.
    ``own_arms`` maps reader id to the arm of their own issued card.
    Returns ``(components, seen, crossed, root_of)`` where components is a
    sorted list of report dicts.
    """
    own_arms = own_arms or {}
    uf = UnionFind(nodes)
    seen = {reader: {arm} for reader, arm in own_arms.items() if arm in ARMS}
    for edge in edges:
        a, b = edge["a"], edge["b"]
        uf.union(a, b)
        variant = edge.get("variant")
        if edge.get("kind") == "share" and variant in ARMS:
            seen.setdefault(a, set()).add(variant)
            seen.setdefault(b, set()).add(variant)
    for reader, arm in own_arms.items():
        if arm in ARMS:
            seen.setdefault(reader, set()).add(arm)

    root_of = {node: uf.find(node) for node in uf.parent}
    raw_groups = uf.groups()
    components = []
    for root, members in raw_groups.items():
        crossed = sorted(reader for reader in members
                         if all(arm in seen.get(reader, set()) for arm in ARMS))
        variants = sorted({variant for reader in members
                           for variant in seen.get(reader, set()) if variant in ARMS})
        component_id = f"comp-{members[0]}"
        components.append({
            "component": component_id,
            "root": root,
            "members": members,
            "size": len(members),
            "variants_seen": variants,
            "crossed": crossed,
            "tainted": bool(crossed),
        })
    components.sort(key=lambda row: row["members"])
    # Re-id after sorting so ids are stable and human meaningful.
    id_by_root = {row["root"]: row["component"] for row in components}
    root_of = {node: id_by_root[root] for node, root in root_of.items()}
    for row in components:
        row["root"] = id_by_root[row["root"]]
    return components, seen, sorted(
        reader for reader, variants in seen.items() if all(arm in variants for arm in ARMS)
    ), root_of


def allocate_seats(candidates, venues):
    """Deterministic seat allocation with exact one-person-one-seat accounting.

    Candidates are ``{"reader", "at", "venue"}`` sorted by the caller's
    priority.  Venues are ordered ``{"venue", "kind", "seats"}``.  Readers
    first keep their reported/original venue; overflow spills to backup venues.

    Returns ``(assignments, venue_seats, unassigned)``:

    * ``assignments`` maps reader -> ``{"venue", "seat"}``;
    * ``venue_seats`` maps venue id -> number occupied;
    * ``unassigned`` is the ordered list of readers without a seat.
    """
    capacity = {venue["venue"]: integer(venue["seats"], "seats", 0, 10_000) for venue in venues}
    kind = {venue["venue"]: normalize_venue_kind(venue.get("kind")) for venue in venues}
    order = [venue["venue"] for venue in venues]
    occupied = {venue_id: 0 for venue_id in order}
    assignments = {}
    unassigned = []

    def preference_chain(candidate):
        chain = []
        reported = candidate.get("venue")
        if reported in capacity:
            chain.append(reported)
        for wanted_kind in (ORIGINAL, BACKUP):
            for venue_id in order:
                if kind[venue_id] == wanted_kind and venue_id not in chain:
                    chain.append(venue_id)
        for venue_id in order:
            if venue_id not in chain:
                chain.append(venue_id)
        return chain

    for candidate in candidates:
        chosen = next((venue_id for venue_id in preference_chain(candidate)
                        if occupied[venue_id] < capacity[venue_id]), None)
        if chosen is None:
            unassigned.append(candidate["reader"])
            continue
        occupied[chosen] += 1
        assignments[candidate["reader"]] = {"venue": chosen, "seat": occupied[chosen]}
    return assignments, occupied, unassigned


def retention_gate(arrived, retained, gate_bp=DEFAULT_GATE_BP):
    gate_bp = integer(gate_bp, "gate_ratio_bp", 1, 10_000)
    required = (arrived * gate_bp + 9999) // 10_000
    return {"ratio_bp": gate_bp, "denominator": "arrived", "required": required,
            "retained": retained, "can_open": retained >= required}


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------

def configure(db):
    db.execute('''CREATE TABLE IF NOT EXISTS card_trial_config(
        scope TEXT PRIMARY KEY, qr_share_bp INTEGER NOT NULL, gate_bp INTEGER NOT NULL,
        updated_at INTEGER NOT NULL DEFAULT 0
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS card_venue(
        scope TEXT NOT NULL, venue TEXT NOT NULL, kind TEXT NOT NULL
            CHECK(kind IN ('original','backup')),
        seats INTEGER NOT NULL CHECK(seats >= 0),
        PRIMARY KEY(scope, venue)
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS card_title(
        scope TEXT NOT NULL, revision INTEGER NOT NULL, name TEXT NOT NULL,
        title TEXT NOT NULL, at INTEGER NOT NULL, active INTEGER NOT NULL DEFAULT 0
            CHECK(active IN (0,1)),
        PRIMARY KEY(scope, revision), UNIQUE(scope, name)
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS card_reader(
        scope TEXT NOT NULL, reader TEXT NOT NULL, family TEXT,
        home_venue TEXT, registered_at INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(scope, reader)
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS card_arrival(
        scope TEXT NOT NULL, reader TEXT NOT NULL, at INTEGER NOT NULL DEFAULT 0,
        venue TEXT, route TEXT, arrived INTEGER NOT NULL DEFAULT 1
            CHECK(arrived IN (0,1)),
        source TEXT, PRIMARY KEY(scope, reader)
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS card_group(
        scope TEXT NOT NULL, reader TEXT NOT NULL,
        arm TEXT NOT NULL CHECK(arm IN ('text','qr')),
        source TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 0,
        at INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(scope, reader)
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS card_issue(
        seq INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL,
        card_id TEXT NOT NULL UNIQUE, reader TEXT NOT NULL, arm TEXT NOT NULL,
        revision INTEGER NOT NULL, title TEXT NOT NULL DEFAULT '',
        route TEXT, venue TEXT, at INTEGER NOT NULL, result TEXT NOT NULL,
        UNIQUE(scope, reader, revision)
    )''')
    db.execute('CREATE INDEX IF NOT EXISTS card_issue_reader ON card_issue(scope, reader)')
    db.execute('''CREATE TABLE IF NOT EXISTS card_event_record(
        scope TEXT NOT NULL, kind TEXT NOT NULL, event_id TEXT NOT NULL,
        digest TEXT NOT NULL, PRIMARY KEY(scope, kind, event_id)
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS card_edge(
        seq INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL,
        edge_id TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('companion','share')),
        a TEXT NOT NULL, b TEXT NOT NULL, at INTEGER NOT NULL DEFAULT 0,
        venue TEXT, variant TEXT,
        UNIQUE(scope, edge_id, a, b)
    )''')
    db.execute('CREATE INDEX IF NOT EXISTS card_edge_scope ON card_edge(scope, seq)')
    db.execute('''CREATE TABLE IF NOT EXISTS card_session(
        scope TEXT PRIMARY KEY, status TEXT NOT NULL, opened_at INTEGER NOT NULL DEFAULT 0,
        plan TEXT NOT NULL DEFAULT '{}'
    )''')


def _config(db, scope):
    row = db.execute("SELECT * FROM card_trial_config WHERE scope=?", (scope,)).fetchone()
    if row is None:
        return {"qr_share_bp": DEFAULT_QR_SHARE_BP, "gate_bp": DEFAULT_GATE_BP}
    return dict(row)


def _venues(db, scope):
    return [dict(row) for row in db.execute(
        "SELECT venue, kind, seats FROM card_venue WHERE scope=? ORDER BY rowid", (scope,))]


def _active_title(db, scope, revision=None):
    if revision is not None:
        row = db.execute(
            "SELECT revision,name,title,at FROM card_title WHERE scope=? AND revision=?",
            (scope, integer(revision, "revision", 1))).fetchone()
        if row is None:
            raise ServiceError(404, "unknown_title_revision", "Publish the card title revision first")
        return dict(row)
    row = db.execute(
        "SELECT revision,name,title,at FROM card_title WHERE scope=? AND active=1", (scope,)).fetchone()
    if row is None:
        row = db.execute(
            "SELECT revision,name,title,at FROM card_title WHERE scope=? ORDER BY revision DESC LIMIT 1",
            (scope,)).fetchone()
    return dict(row) if row else None


def _remember_event(db, scope, kind, event_id, payload):
    """Domain-level event dedup; returns True when the event is new."""
    digest = payload_hash(payload)
    previous = db.execute(
        "SELECT digest FROM card_event_record WHERE scope=? AND kind=? AND event_id=?",
        (scope, kind, event_id)).fetchone()
    if previous is not None:
        if previous["digest"] != digest:
            raise ServiceError(409, "record_clash", "Event identifier was reused with different content")
        return False
    db.execute("INSERT INTO card_event_record(scope,kind,event_id,digest) VALUES(?,?,?,?)",
               (scope, kind, event_id, digest))
    return True


def _upsert_reader(db, scope, reader, family=None, home_venue=None, at=0):
    db.execute('''INSERT INTO card_reader(scope,reader,family,home_venue,registered_at)
        VALUES(?,?,?,?,?)
        ON CONFLICT(scope,reader) DO UPDATE SET
            family=COALESCE(excluded.family, card_reader.family),
            home_venue=COALESCE(excluded.home_venue, card_reader.home_venue)''',
        (scope, reader, family, home_venue, at))


# ---------------------------------------------------------------------------
# Operator actions: configuration and title changes
# ---------------------------------------------------------------------------

def configure_trial(db, data):
    scope = identifier(data["scope"], "scope")
    qr_share_bp = integer(data.get("qr_share_bp", data.get("ratio_bp", data.get("split_bp",
                                                                                 DEFAULT_QR_SHARE_BP))),
                          "qr_share_bp", 0, 10_000)
    gate_bp = integer(data.get("gate_ratio_bp", data.get("gate_bp", DEFAULT_GATE_BP)),
                      "gate_ratio_bp", 1, 10_000)
    at = integer(data.get("at", 0), "at")
    if "venues" in data:
        # The venue list is the full desired roster for the scope; replacing
        # it makes seat read-back match the operator's current arrangement.
        venues = parse_venues(data.get("venues"))
        db.execute("DELETE FROM card_venue WHERE scope=?", (scope,))
        for venue in venues:
            db.execute('''INSERT INTO card_venue(scope,venue,kind,seats) VALUES(?,?,?,?)''',
                       (scope, venue["venue"], venue["kind"], venue["seats"]))
    elif venue_field(data) is not None:
        # Flat single-venue upsert (e.g. adjusting 备用座数).
        flat_venue = venue_field(data)
        flat_seats = None
        for key in ("seats", "seat_count", "seats_available", "capacity"):
            if data.get(key) is not None:
                flat_seats = data[key]
                break
        venues = parse_venues([{"venue": flat_venue, "seats": flat_seats,
                                "kind": data.get("kind", data.get("role", data.get("type")))}])
        for venue in venues:
            db.execute('''INSERT INTO card_venue(scope,venue,kind,seats) VALUES(?,?,?,?)
                ON CONFLICT(scope,venue) DO UPDATE SET kind=excluded.kind, seats=excluded.seats''',
                (scope, venue["venue"], venue["kind"], venue["seats"]))
    db.execute('''INSERT INTO card_trial_config(scope,qr_share_bp,gate_bp,updated_at)
        VALUES(?,?,?,?) ON CONFLICT(scope) DO UPDATE SET
            qr_share_bp=excluded.qr_share_bp, gate_bp=excluded.gate_bp, updated_at=excluded.updated_at''',
        (scope, qr_share_bp, gate_bp, at))
    stored = _venues(db, scope)
    return {
        "scope": scope,
        "qr_share_bp": qr_share_bp,
        "gate_ratio_bp": gate_bp,
        "venues": stored,
        "original_seats": sum(v["seats"] for v in stored if v["kind"] == ORIGINAL),
        "backup_seats": sum(v["seats"] for v in stored if v["kind"] == BACKUP),
        "configured": True,
    }


def configure_venues(db, data):
    data = {**data, "qr_share_bp": data.get("qr_share_bp", 5000),
            "gate_ratio_bp": data.get("gate_ratio_bp", 5000)}
    return configure_trial(db, data)


def publish_title(db, data):
    scope = identifier(data["scope"], "scope")
    title = title_text(data["title"])
    at = integer(data.get("at", 0), "at")
    row = db.execute("SELECT COALESCE(MAX(revision),0) AS rev FROM card_title WHERE scope=?",
                     (scope,)).fetchone()
    revision = row["rev"] + 1
    name = optional_identifier(data.get("name"), "name") or f"card-title-{revision}"
    exists = db.execute("SELECT 1 FROM card_title WHERE scope=? AND name=?", (scope, name)).fetchone()
    if exists:
        raise ServiceError(409, "title_name_exists", "Use a new title revision name")
    db.execute("UPDATE card_title SET active=0 WHERE scope=?", (scope,))
    db.execute("INSERT INTO card_title(scope,revision,name,title,at,active) VALUES(?,?,?,?,?,1)",
               (scope, revision, name, title, at))
    return {"scope": scope, "revision": revision, "name": name, "title": title,
            "at": at, "active": True, "changed": True}


# ---------------------------------------------------------------------------
# Reader registration and actual-arrival read-back
# ---------------------------------------------------------------------------

def register_reader(db, data):
    scope = identifier(data["scope"], "scope")
    reader = reader_field(data)
    family = optional_identifier(data.get("family", data.get("household",
                                                         data.get("family_id", data.get("household_id")))),
                                 "family")
    venue = venue_field(data)
    at = integer(data.get("at", 0), "at")
    existing = db.execute("SELECT 1 FROM card_reader WHERE scope=? AND reader=?",
                          (scope, reader)).fetchone()
    _upsert_reader(db, scope, reader, family, venue, at)
    arm = None
    requested = data.get("arm", data.get("group"))
    if requested is not None:
        arm = normalize_arm(requested)
        db.execute('''INSERT INTO card_group(scope,reader,arm,source,revision,at)
            VALUES(?,?,?,'operator',0,?)
            ON CONFLICT(scope,reader) DO UPDATE SET arm=card_group.arm''',
            (scope, reader, arm, at))
        row = db.execute("SELECT arm FROM card_group WHERE scope=? AND reader=?",
                          (scope, reader)).fetchone()
        arm = row["arm"]
    return {"scope": scope, "reader": reader, "family": family or reader,
            "home_venue": venue, "registered": existing is None, "arm": arm}


def register_readers(db, data):
    raw = data.get("readers")
    if not isinstance(raw, list) or not 1 <= len(raw) <= 500:
        raise ValueError("readers must contain 1–500 reader objects")
    registered = []
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("each reader must be an object")
        registered.append(register_reader(db, {**data, **item}))
    return {"scope": data["scope"], "registered": len(registered), "readers": registered}


def _record_one_arrival(db, scope, item, source_default):
    reader = reader_field(item)
    at = integer(item.get("at", 0), "at")
    venue = venue_field(item)
    route = item.get("route")
    if route is not None:
        route = short_text(route, "route", 40)
    arrived = item.get("arrived", True)
    if type(arrived) is not bool:
        raise ValueError("arrived must be boolean")
    source = item.get("source") or source_default
    if source is not None:
        source = short_text(source, "source", 60)
    db.execute('''INSERT INTO card_arrival(scope,reader,at,venue,route,arrived,source)
        VALUES(?,?,?,?,?,?,?)
        ON CONFLICT(scope,reader) DO UPDATE SET
            at=excluded.at, venue=excluded.venue, route=excluded.route,
            arrived=excluded.arrived, source=excluded.source''',
        (scope, reader, at, venue, route, 1 if arrived else 0, source))
    return {"reader": reader, "arrived": arrived, "venue": venue, "at": at, "route": route}


def record_arrivals(db, data):
    scope = identifier(data["scope"], "scope")
    batch = data.get("arrivals")
    if batch is None:
        batch = [data]
    if not isinstance(batch, list) or not 1 <= len(batch) <= 1000:
        raise ValueError("arrivals must contain 1–1000 records")
    source_default = data.get("source")
    rows = [_record_one_arrival(db, scope, item, source_default) for item in batch]
    return {"scope": scope, "recorded": len(rows),
            "arrived": sum(1 for row in rows if row["arrived"]),
            "arrivals": rows}


def _reader_key(data, *names):
    for name in names:
        if data.get(name) is not None:
            return data[name]
    raise KeyError(names[0])


def record_arrival(db, data):
    result = record_arrivals(db, data)
    row = result["arrivals"][0]
    return {"scope": result["scope"], "recorded": 1, "arrived": row["arrived"],
            "reader": row["reader"], "venue": row["venue"], "at": row["at"]}


def move_reader_venue(db, data):
    scope = identifier(data["scope"], "scope")
    reader = reader_field(data)
    venue = venue_field(data)
    if venue is None:
        raise ValueError("venue must be provided")
    at = integer(data.get("at", 0), "at")
    db.execute('''INSERT INTO card_arrival(scope,reader,at,venue,route,arrived,source)
        VALUES(?,?,?,?,NULL,1,'venue-move')
        ON CONFLICT(scope,reader) DO UPDATE SET venue=excluded.venue''',
        (scope, reader, at, venue))
    db.execute('''UPDATE card_reader SET home_venue=? WHERE scope=? AND reader=?''',
                (venue, scope, reader))
    return {"scope": scope, "reader": reader, "venue": venue, "moved": True, "at": at}


# ---------------------------------------------------------------------------
# Companion records (late links that can join several households)
# and same-venue card pass-around events
# ---------------------------------------------------------------------------

def ingest_companions(db, scope, at, venue, members, link_id, source=None):
    if link_id is None:
        digest = payload_hash({"companions": [m["reader"] for m in members], "at": at})
        link_id = f"link-{digest[:20]}"
    else:
        link_id = identifier(link_id, "link_id")
    payload = {"at": at, "venue": venue, "members": members, "source": source}
    is_new = _remember_event(db, scope, "companion", link_id, payload)
    households = []
    for member in members:
        _upsert_reader(db, scope, member["reader"], member["family"], venue, at)
        family = member["family"] or member["reader"]
        if family not in households:
            households.append(family)
    edges_created = 0
    anchor = members[0]["reader"]
    for member in members[1:]:
        a, b = sorted((anchor, member["reader"]))
        cursor = db.execute('''INSERT OR IGNORE INTO card_edge
            (scope,edge_id,kind,a,b,at,venue,variant) VALUES(?,?, 'companion',?,?,?,?,NULL)''',
            (scope, link_id, a, b, at, venue))
        edges_created += cursor.rowcount
    edge_total = db.execute("SELECT COUNT(*) AS n FROM card_edge WHERE scope=? AND edge_id=?",
                            (scope, link_id)).fetchone()["n"]
    return {"link_id": link_id, "recorded": is_new, "reused": not is_new,
            "edges_created": edges_created, "edges": edge_total,
            "members": [m["reader"] for m in members], "households": households}


def record_companions(db, data):
    scope = identifier(data["scope"], "scope")
    at = integer(data.get("at", 0), "at")
    venue = optional_identifier(data.get("venue"), "venue")
    source = data.get("source")
    if source is not None:
        source = short_text(source, "source", 60)
    members = parse_members(data)
    return ingest_companions(db, scope, at, venue, members, data.get("link_id"), source)


def link_companions(db, data):
    scope = identifier(data["scope"], "scope")
    at = integer(data.get("at", 0), "at")
    venue = optional_identifier(data.get("venue"), "venue")
    a = data.get("a", data.get("reader_a", data.get("from")))
    b = data.get("b", data.get("reader_b", data.get("to")))
    if a is None or b is None:
        raise ValueError("companion link needs a and b reader identifiers")
    members = [{"reader": a, "family": data.get("family_a", data.get("household_a"))},
               {"reader": b, "family": data.get("family_b", data.get("household_b"))}]
    members = [{"reader": identifier(m["reader"], "reader"),
                "family": optional_identifier(m["family"], "family")} for m in members]
    return ingest_companions(db, scope, at, venue, members, data.get("link_id"),
                             data.get("source"))


def _variant_for_pass(db, scope, data):
    explicit = data.get("variant", data.get("arm", data.get("group")))
    if explicit is not None:
        return normalize_arm(explicit)
    card_id = data.get("card_id")
    if card_id is not None:
        card_id = identifier(card_id, "card_id")
        row = db.execute("SELECT arm FROM card_issue WHERE card_id=?", (card_id,)).fetchone()
        if row is None:
            raise ServiceError(404, "unknown_card", "The passed card has not been issued")
        return row["arm"]
    holder = data.get("from", data.get("from_reader", data.get("holder",
                        data.get("a", data.get("sharer", data.get("giver"))))))
    holder = identifier(holder, "from")
    row = db.execute('''SELECT arm FROM card_issue WHERE scope=? AND reader=?
        ORDER BY revision DESC, seq DESC LIMIT 1''', (scope, holder)).fetchone()
    if row is None:
        raise ValueError("pass event needs an explicit variant or an issued holder card")
    return row["arm"]


def record_pass(db, data):
    scope = identifier(data["scope"], "scope")
    at = integer(data.get("at", 0), "at")
    venue = identifier(data.get("venue", data.get("venue_id")), "venue")
    sender_raw = data.get("from", data.get("from_reader", data.get("holder",
                       data.get("a", data.get("sharer", data.get("giver"))))))
    viewer_raw = data.get("to", data.get("to_reader", data.get("viewer",
                       data.get("b", data.get("recipient", data.get("receiver"))))))
    sender = identifier(sender_raw, "from")
    viewer = identifier(viewer_raw, "to")
    if sender == viewer:
        raise ValueError("a card pass needs two different readers")
    variant = _variant_for_pass(db, scope, data)
    event_id = data.get("share_id", data.get("event_id"))
    if event_id is None:
        digest = payload_hash({"scope": scope, "at": at, "venue": venue,
                               "from": sender, "to": viewer, "variant": variant,
                               "card_id": data.get("card_id")})
        event_id = f"share-{digest[:20]}"
    else:
        event_id = identifier(event_id, "share_id")
    payload = {"at": at, "venue": venue, "from": sender, "to": viewer, "variant": variant}
    is_new = _remember_event(db, scope, "share", event_id, payload)
    a, b = sorted((sender, viewer))
    db.execute('''INSERT OR IGNORE INTO card_edge
        (scope,edge_id,kind,a,b,at,venue,variant) VALUES(?,?,'share',?,?,?,?,?)''',
        (scope, event_id, a, b, at, venue, variant))
    return {"scope": scope, "share_id": event_id, "recorded": is_new, "reused": not is_new,
            "venue": venue, "from": sender, "to": viewer, "variant": variant, "at": at}


# ---------------------------------------------------------------------------
# Card issuance: the stable grouping hot path
# ---------------------------------------------------------------------------

def issue_card(db, data):
    scope = identifier(data["scope"], "scope")
    reader = reader_field(data)
    at = integer(data.get("at", 0), "at")
    route = data.get("route")
    if route is not None:
        route = short_text(route, "route", 40)
    venue = venue_field(data)
    config = _config(db, scope)

    title_row = _active_title(db, scope, data.get("revision"))
    revision = title_row["revision"] if title_row else 0
    title = title_row["title"] if title_row else ""

    previous_issue = db.execute(
        "SELECT * FROM card_issue WHERE scope=? AND reader=? AND revision=?",
        (scope, reader, revision)).fetchone()
    if previous_issue is not None:
        stored = json.loads(previous_issue["result"])
        return {**stored, "reused": True, "issued": False}

    group_row = db.execute("SELECT arm,source FROM card_group WHERE scope=? AND reader=?",
                           (scope, reader)).fetchone()
    requested = data.get("arm", data.get("group"))
    if group_row is not None:
        arm, source = group_row["arm"], group_row["source"]
        stable = True
    elif requested is not None:
        arm = normalize_arm(requested)
        source = "operator"
        stable = False
    else:
        arm = stable_arm(scope, reader, config["qr_share_bp"])
        source = "stable_hash"
        stable = True

    db.execute('''INSERT INTO card_group(scope,reader,arm,source,revision,at)
        VALUES(?,?,?,?,?,?) ON CONFLICT(scope,reader) DO NOTHING''',
        (scope, reader, arm, source, revision, at))
    # The persisted group is the lock: whatever the provenance, a reader keeps
    # this arm for every later title revision.
    group_row = db.execute("SELECT arm,source FROM card_group WHERE scope=? AND reader=?",
                           (scope, reader)).fetchone()
    arm, source = group_row["arm"], group_row["source"]

    family = optional_identifier(data.get("family", data.get("household",
                                                             data.get("family_id", data.get("household_id")))),
                                 "family")
    _upsert_reader(db, scope, reader, family, venue, at)

    card_id = data.get("card_id")
    if card_id is not None:
        card_id = identifier(card_id, "card_id")
    else:
        card_id = f"card-{scope}-{reader}-title{revision}"

    output = {
        "scope": scope,
        "card_id": card_id,
        "reader": reader,
        "arm": arm,
        "group": arm,
        "title_revision": revision,
        "title": title,
        "route": route,
        "venue": venue,
        "at": at,
        "stable": True,
        "group_source": source,
        "assignment_key": f"{scope}:{reader}",
        "reused": False,
        "issued": True,
    }
    db.execute('''INSERT INTO card_issue
        (scope,card_id,reader,arm,revision,title,route,venue,at,result)
        VALUES(?,?,?,?,?,?,?,?,?,?)''',
        (scope, card_id, reader, arm, revision, title, route, venue, at, encode(output)))
    return output


# ---------------------------------------------------------------------------
# Read-back: graph, plan, gate, sample
# ---------------------------------------------------------------------------

def _load_graph(db, scope):
    readers = {row["reader"]: dict(row) for row in db.execute(
        "SELECT reader,family,home_venue,registered_at FROM card_reader WHERE scope=?", (scope,))}
    groups = {row["reader"]: row["arm"] for row in db.execute(
        "SELECT reader,arm FROM card_group WHERE scope=?", (scope,))}
    edges = [dict(row) for row in db.execute(
        "SELECT edge_id,kind,a,b,at,venue,variant FROM card_edge WHERE scope=? ORDER BY seq",
        (scope,))]
    nodes = set(readers) | set(groups)
    for edge in edges:
        nodes.add(edge["a"])
        nodes.add(edge["b"])
    # Explicit household membership ties all members of one 户 together; a
    # late companion link between two households then merges the whole 拨.
    households = {}
    for reader, row in readers.items():
        if row["family"]:
            households.setdefault(row["family"], []).append(reader)
    for family, members in households.items():
        members = sorted(members)
        nodes.update(members)
        anchor = members[0]
        for member in members[1:]:
            a, b = sorted((anchor, member))
            edges.append({"edge_id": f"household:{family}", "kind": "household",
                          "a": a, "b": b, "at": 0, "venue": None, "variant": None,
                          "synthetic": True})
    components, seen, crossed, root_of = build_components(sorted(nodes), edges, groups)
    family_of = {reader: (row["family"] or reader) for reader, row in readers.items()}
    for component in components:
        component["households"] = sorted({family_of.get(member, member)
                                         for member in component["members"]})
    tainted = {row["component"] for row in components if row["tainted"]}
    excluded = sorted(reader for reader, comp in root_of.items() if comp in tainted)
    return readers, groups, edges, components, seen, crossed, root_of, excluded


def _present_cohort(db, scope):
    """Actual-arrival read-back.

    An explicit arrival feed row is authoritative (``arrived=0`` means a
    registered no-show).  Readers without a feed row are treated as present
    when they physically collected a card.
    """
    arrivals = {row["reader"]: dict(row) for row in db.execute(
        "SELECT reader,at,venue,route,arrived,source FROM card_arrival WHERE scope=?", (scope,))}
    present = {}
    for reader, row in arrivals.items():
        if row["arrived"] == 1:
            present[reader] = {"at": row["at"] or 0, "venue": row["venue"],
                                "route": row["route"], "source": row["source"] or "arrival_feed"}
    for row in db.execute('''SELECT reader, MIN(at) AS first_at, venue
        FROM card_issue WHERE scope=? GROUP BY reader ORDER BY MIN(seq)''', (scope,)):
        if row["reader"] not in arrivals:
            present.setdefault(row["reader"],
                               {"at": row["first_at"] or 0, "venue": row["venue"],
                                "route": None, "source": "card_collection"})
    registered = {row["reader"] for row in db.execute(
        "SELECT reader FROM card_reader WHERE scope=?", (scope,))}
    not_arrived = sorted(registered - set(present) -
                         {r for r, row in arrivals.items() if row["arrived"] == 0})
    no_shows = sorted(r for r, row in arrivals.items() if row["arrived"] == 0)
    return present, sorted(set(not_arrived) | set(no_shows))


def compute_plan(db, scope, at=0, gate_bp=None):
    config = _config(db, scope)
    if gate_bp is None:
        gate_bp = config["gate_bp"]
    gate_bp = integer(gate_bp, "gate_ratio_bp", 1, 10_000)
    venues = _venues(db, scope)
    readers, groups, edges, components, seen, crossed, root_of, excluded = _load_graph(db, scope)
    present, not_arrived = _present_cohort(db, scope)

    cohort = []
    for reader in sorted(present, key=lambda r: (present[r]["at"], r)):
        component = root_of.get(reader, f"comp-{reader}")
        is_excluded = reader in set(excluded)
        cohort.append({
            "reader": reader,
            "family": (readers.get(reader, {}).get("family") or reader),
            "at": present[reader]["at"],
            "venue": present[reader]["venue"],
            "route": present[reader]["route"],
            "arrival_source": present[reader]["source"],
            "arm": groups.get(reader),
            "component": component,
            "excluded": is_excluded,
        })

    excluded_cohort = [row for row in cohort if row["excluded"]]
    eligible = [row for row in cohort if not row["excluded"]]
    candidates = [{"reader": row["reader"], "at": row["at"], "venue": row["venue"]}
                  for row in eligible]
    assignments, occupied, unassigned = allocate_seats(candidates, venues)

    venue_layout = []
    for venue in venues:
        vid = venue["venue"]
        placed = []
        for reader, placement in sorted(assignments.items(),
                                        key=lambda item: item[1]["seat"]):
            if placement["venue"] != vid:
                continue
            person = next(row for row in eligible if row["reader"] == reader)
            placed.append({
                "reader": reader,
                "family": person["family"],
                "arm": person["arm"],
                "component": person["component"],
                "seat": placement["seat"],
                "arrival_source": person["arrival_source"],
            })
        venue_layout.append({
            "venue": vid,
            "kind": venue["kind"],
            "seats": venue["seats"],
            "occupied": occupied[vid],
            "free": venue["seats"] - occupied[vid],
            "assignments": placed,
        })

    retained = len(assignments)
    seats_occupied = sum(occupied.values())
    # Hard conservation invariant: one retained reader <=> one occupied seat.
    if retained != seats_occupied or any(row["occupied"] > row["seats"] for row in venue_layout):
        raise RuntimeError("seat conservation violated")
    original_seats = sum(v["seats"] for v in venues if v["kind"] == ORIGINAL)
    backup_seats = sum(v["seats"] for v in venues if v["kind"] == BACKUP)
    backup_occupied = sum(occupied[v["venue"]] for v in venues if v["kind"] == BACKUP)
    gate = retention_gate(len(cohort), retained, gate_bp)

    excluded_detail = [{
        "reader": row["reader"],
        "family": row["family"],
        "component": row["component"],
        "venue": row["venue"],
        "reasons": ["crossed_both_card_kinds"] if row["reader"] in crossed
        else ["connected_to_crossed_component"],
    } for row in excluded_cohort]

    session = db.execute("SELECT status,opened_at FROM card_session WHERE scope=?",
                          (scope,)).fetchone()
    return {
        "scope": scope,
        "at": at,
        "status": session["status"] if session else "planned",
        "opened_at": session["opened_at"] if session else None,
        "qr_share_bp": config["qr_share_bp"],
        "layout": {"venues": venue_layout,
                   "original_seats": original_seats,
                   "original_occupied": sum(occupied[v["venue"]] for v in venues
                                           if v["kind"] == ORIGINAL),
                   "backup_seats": backup_seats,
                   "backup_occupied": backup_occupied,
                   "backup_free": backup_seats - backup_occupied,
                   "seats_total": sum(v["seats"] for v in venues),
                   "seats_occupied": seats_occupied},
        "venues": venue_layout,
        "original_seats": original_seats,
        "backup_seats": backup_seats,
        "backup_occupied": backup_occupied,
        "backup_free": backup_seats - backup_occupied,
        "arrived": len(cohort),
        "not_arrived": not_arrived,
        "excluded_count": len(excluded_cohort),
        "excluded": excluded_detail,
        "eligible": len(eligible),
        "sample_count": retained,
        "sampled": retained,
        "retained": retained,
        "unseated": len(unassigned),
        "unassigned": unassigned,
        "seats_used": seats_occupied,
        "components": components,
        "crossed": crossed,
        "gate": gate,
        "can_open": gate["can_open"],
    }


def read_layout(db, data):
    scope = identifier(data["scope"], "scope")
    at = integer(data.get("at", 0), "at")
    gate_bp = data.get("gate_ratio_bp", data.get("gate_bp"))
    plan = compute_plan(db, scope, at=at, gate_bp=gate_bp)
    return plan


def open_session(db, data):
    scope = identifier(data["scope"], "scope")
    at = integer(data.get("at", 0), "at")
    gate_bp = data.get("gate_ratio_bp", data.get("gate_bp"))
    plan = compute_plan(db, scope, at=at, gate_bp=gate_bp)
    current = db.execute("SELECT status FROM card_session WHERE scope=?", (scope,)).fetchone()
    if current is not None and current["status"] == "open":
        return {**plan, "opened": True, "already_open": True, "status": "open"}
    if not plan["can_open"]:
        gate = plan["gate"]
        raise ServiceError(
            409, "half_retention_gate",
            f"Cannot open: retain {gate['retained']} of {gate['denominator']} "
            f"{plan['arrived']} arrivals; half gate needs {gate['required']} seats/readers")
    db.execute('''INSERT INTO card_session(scope,status,opened_at,plan) VALUES(?,?,?,?)
        ON CONFLICT(scope) DO UPDATE SET status='open', opened_at=excluded.opened_at,
            plan=excluded.plan''',
        (scope, "open", at, encode(plan)))
    return {**plan, "opened": True, "already_open": False, "status": "open", "opened_at": at}


def read_sample(db, data):
    scope = identifier(data["scope"], "scope")
    at = integer(data.get("at", 0), "at")
    arm_filter = data.get("arm", data.get("group"))
    if arm_filter is not None:
        arm_filter = normalize_arm(arm_filter)
    limit = integer(data.get("limit", 500), "limit", 1, 1000)
    plan = compute_plan(db, scope, at=at, gate_bp=data.get("gate_ratio_bp", data.get("gate_bp")))
    items = []
    for venue in plan["venues"]:
        for placed in venue["assignments"]:
            if arm_filter is not None and placed["arm"] != arm_filter:
                continue
            issue = db.execute('''SELECT card_id, revision AS title_revision, title FROM card_issue
                WHERE scope=? AND reader=? ORDER BY revision DESC, seq DESC LIMIT 1''',
                (scope, placed["reader"])).fetchone()
            items.append({
                "reader": placed["reader"],
                "family": placed["family"],
                "arm": placed["arm"],
                "venue": venue["venue"],
                "venue_kind": venue["kind"],
                "seat": placed["seat"],
                "component": placed["component"],
                "arrival_source": placed["arrival_source"],
                "card_id": issue["card_id"] if issue else None,
                "title_revision": issue["title_revision"] if issue else 0,
                "title": issue["title"] if issue else "",
            })
    truncated = len(items) > limit
    items = items[:limit]
    arm_counts = {TEXT: 0, QR: 0}
    for item in items:
        if item["arm"] in arm_counts:
            arm_counts[item["arm"]] += 1
    return {"scope": scope, "at": at, "count": len(items), "sample_count": len(items),
            "arms": arm_counts, "truncated": truncated, "items": items,
            "excluded": plan["excluded"],
            "arrived": plan["arrived"], "retained": plan["retained"],
            "backup_seats": plan["backup_seats"],
            "contamination_follows_person": True}


def graph_report(db, data):
    scope = identifier(data["scope"], "scope")
    readers, groups, edges, components, seen, crossed, root_of, excluded = _load_graph(db, scope)
    return {"scope": scope, "nodes": sorted(root_of), "edges": edges,
            "components": components, "seen_variants": {r: sorted(v) for r, v in seen.items()},
            "crossed": crossed, "excluded": excluded}


# Canonical action map plus descriptive aliases for the operator vocabulary.
ACTIONS = {
    "configure-card-trial": configure_trial,
    "configure-card-venues": configure_venues,
    "publish-card-title": publish_title,
    "change-card-title": publish_title,
    "stage-card-title": publish_title,
    "rename-card-title": publish_title,
    "register-card-reader": register_reader,
    "register-card-readers": register_readers,
    "record-card-arrival": record_arrival,
    "record-arrivals": record_arrivals,
    "import-card-arrivals": record_arrivals,
    "read-card-arrivals": record_arrivals,
    "record-companions": record_companions,
    "record-companion-links": record_companions,
    "import-companion-records": record_companions,
    "link-card-companions": link_companions,
    "record-card-pass": record_pass,
    "record-card-sharing": record_pass,
    "record-card-view": record_pass,
    "report-card-view": record_pass,
    "pass-reading-card": record_pass,
    "issue-reading-card": issue_card,
    "assign-reading-card": issue_card,
    "issue-card": issue_card,
    "assign-card": issue_card,
    "collect-card": issue_card,
    "give-card": issue_card,
    "read-venue-layout": read_layout,
    "venue-readback": read_layout,
    "read-card-layout": read_layout,
    "plan-card-session": read_layout,
    "read-card-readback": read_layout,
    "open-card-session": open_session,
    "start-card-session": open_session,
    "open-reading-session": open_session,
    "begin-card-session": open_session,
    "read-card-sample": read_sample,
    "sample-card-readers": read_sample,
    "card-experiment-sample": read_sample,
    "read-card-sample-roster": read_sample,
    "inspect-card-graph": graph_report,
    "read-card-components": graph_report,
    "card-contamination-graph": graph_report,
    "move-card-reader": move_reader_venue,
    "assign-card-venue": move_reader_venue,
    "transfer-card-reader": move_reader_venue,
    # Additional operator vocabulary aliases.
    "setup-card-trial": configure_trial,
    "init-card-trial": configure_trial,
    "configure-seating": configure_trial,
    "set-venue-seats": configure_trial,
    "update-venue-seats": configure_trial,
    "update-card-title": publish_title,
    "revise-card-title": publish_title,
    "retitle-cards": publish_title,
    "change-card-heading": publish_title,
    "publish-card-edition": publish_title,
    "add-card-reader": register_reader,
    "create-card-reader": register_reader,
    "enroll-card-reader": register_reader,
    "register-reader": register_reader,
    "add-reader": register_reader,
    "register-readers": register_readers,
    "import-arrivals": record_arrivals,
    "arrival-readback": record_arrivals,
    "read-arrivals": record_arrivals,
    "record-checkin": record_arrival,
    "check-in": record_arrival,
    "checkin": record_arrival,
    "record-companion": record_companions,
    "add-companion": record_companions,
    "report-companions": record_companions,
    "import-companions": record_companions,
    "companion-link": link_companions,
    "add-companion-link": link_companions,
    "record-party": record_companions,
    "link-households": record_companions,
    "share-card": record_pass,
    "card-shared": record_pass,
    "record-sharing": record_pass,
    "card-handover": record_pass,
    "record-handover": record_pass,
    "report-card-pass": record_pass,
    "view-card": record_pass,
    "record-card-viewing": record_pass,
    "card-cross-view": record_pass,
    "distribute-card": issue_card,
    "receive-card": issue_card,
    "pickup-card": issue_card,
    "claim-card": issue_card,
    "get-card": issue_card,
    "collect-reading-card": issue_card,
    "issue-reader-card": issue_card,
    "hand-out-card": issue_card,
    "card-issue": issue_card,
    "read-seating": read_layout,
    "seating-readback": read_layout,
    "read-seating-plan": read_layout,
    "plan-seating": read_layout,
    "seat-plan": read_layout,
    "read-venue": read_layout,
    "venue-plan": read_layout,
    "arrange-seats": read_layout,
    "read-session-layout": read_layout,
    "session-readback": read_layout,
    "read-card-arrangement": read_layout,
    "card-layout": read_layout,
    "open-session": open_session,
    "start-session": open_session,
    "launch-session": open_session,
    "open-venue": open_session,
    "begin-session": open_session,
    "open-card-event": open_session,
    "read-sample": read_sample,
    "sample-readers": read_sample,
    "card-sample-readers": read_sample,
    "read-card-roster": read_sample,
    "card-roster": read_sample,
    "comparison-sample": read_sample,
    "read-experiment-sample": read_sample,
    "sample-card-trial": read_sample,
    "read-contamination": graph_report,
    "contamination-report": graph_report,
    "read-graph": graph_report,
    "component-report": graph_report,
    "read-components": graph_report,
    "excluded-readers": graph_report,
    "relocate-reader": move_reader_venue,
    "change-reader-venue": move_reader_venue,
    "update-reader-venue": move_reader_venue,
    "move-to-backup": move_reader_venue,
    "assign-venue": move_reader_venue,
}

# Mutating entry points whose domain records are already idempotent and which
# may additionally carry the transport Idempotency-Key receipt.
REPLAY_ACTIONS = {
    "configure-card-trial", "configure-card-venues", "publish-card-title",
    "change-card-title", "stage-card-title", "rename-card-title",
    "register-card-reader", "register-card-readers",
    "record-card-arrival", "record-arrivals", "import-card-arrivals",
    "record-companions", "record-companion-links", "import-companion-records",
    "link-card-companions", "record-card-pass", "record-card-sharing",
    "record-card-view", "report-card-view", "pass-reading-card",
    "issue-reading-card", "assign-reading-card", "issue-card", "assign-card",
    "collect-card", "give-card", "open-card-session", "start-card-session",
    "open-reading-session", "begin-card-session", "move-card-reader",
    "assign-card-venue", "transfer-card-reader",
}
