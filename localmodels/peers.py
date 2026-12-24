"""peers - other Macs' hubs as more copies of a family: when this Mac's slots are full, its door sends a family's next
request to a peer Mac that has the same model loaded, over the Thunderbolt Bridge, and the answer comes back through it.

Every Mac runs the same hub. The Mac the projects run on is the front: its settings name each peer and its address
("peers": {"<name>": {"url": "http://<address>:1235"}}). A peer's settings say where it listens for the front
("serve": {"address": "<its Thunderbolt Bridge address>"}). Both hold the same token in peer-token (mode 0600, beside the
settings; never in the repo or in models.json). The authenticated link supports inference, local off/on, and requests to
load downloaded embedding models for a peers-only front. Swaps, recycles and the dashboard are loopback-only.

  report()      what a peer tells a front (GET /hub/peer): each family loaded there with its copies, its slots, how many
                are busy and how many of those a front's requests hold, its fingerprint, its maintenance, its keeper's
                warnings. Never content.
  LINK          the front's side, in the door: it looks at each peer every 2 s (backoff from 2 s to 10 s when one
                does not answer; a refused token is not tried again until the token or the settings change, or 5
                minutes pass; a peer in maintenance is skipped until its window ends). A family a peer has loaded with
                the same fingerprint counts as one more copy, with the slots the peer has free for this Mac: local slots
                first, then the peers', in the door's one queue (people first), and never more in flight to a peer than
                it said it had free. A request a peer could not take, before any byte reached the program, is sent
                again here (gateway.generate).
  view()        the front's look at its peers, from link.json (the door writes it), for every screen.

A model's identity across Macs (fingerprint, match): the family id in the settings, the variant LM Studio loaded
(`lms ps --json` selectedVariant, e.g. qwen/qwen3.6-35b-a3b@8bit), its size in bytes, its format, and a digest of its
definition in LM Studio (~/.lmstudio/hub/models/<key>/model.yaml and manifest.json, which carry its prompt template and
sampling). The same key can be another quantization on another Mac, and weights copied without their definition load
under another key with no template: neither is the same model, and the screens say why.

The network: fixed addresses on the Thunderbolt Bridge (169.254 addresses change at every restart, and with two link-local
interfaces on one cable the traffic may take the slow one); a peer's listener is bound to the interface that holds its
address; route_of() says which interface the route to a peer takes. macOS's Local Network permission can block a
LaunchAgent's connections to the local network with "no route to host" and no prompt: reach_words() says where to turn it
on. LM Link (LM Studio's own linking) is not used: llmshare leaves its rows (deviceIdentifier set) out of the listing.
"""
import collections, errno, hashlib, hmac, http.client, ipaddress, json, os, re, secrets, shlex, socket, subprocess, threading, time, urllib.parse

from . import VERSION, errors, llmshare, maint, ownership

TOKEN_FILE = STATE = EVENTS = None   # peer-token (the same on every Mac of the set; mode 0600), link.json (the front's look at
                                     # its peers) and link-events.jsonl (each change of a peer's state: time, peer, from, to, why)


@llmshare.on_state
def _state_paths(root):
    global TOKEN_FILE, STATE, EVENTS
    TOKEN_FILE, STATE, EVENTS = (os.path.join(root, f) for f in ('peer-token', 'link.json', 'link-events.jsonl'))


LMSTUDIO_HOME = (os.path.dirname(os.path.dirname(llmshare.LMS)) if llmshare.LMS.endswith(os.sep + os.path.join('bin', 'lms'))
                 else os.path.expanduser('~/.lmstudio'))
NAME = re.compile(r'^[A-Za-z0-9._-]{1,40}$')
SSH_TARGET = re.compile(r'(?:[A-Za-z0-9._-]+@)?(?:[A-Za-z0-9._-]+|\[[0-9A-Fa-f:.%]+\])$')
ON = ' on '                    # a copy on a peer is "<family> on <peer>": model ids hold no spaces, so it is never a local id
POLL, BACKOFF_MAX, REFUSED_AGAIN, ROUTE_EVERY, WRITE_EVERY = 2.0, 10.0, 300.0, 300.0, 10.0   # a peer is only ever on a direct link: a look at one that is away costs a connect timeout at most
STRIKES, STRIKE_WINDOW = 3, 60   # requests a peer failed though its look was fine, within this many seconds: it is backed off
PEER_WAIT = 5                  # seconds a peer's door may keep this Mac's request waiting for a slot before it answers 503
BUSY_TRIES = 12                # switched off to peers only: the refusals for want of a slot or room in time (PEER_WAIT each) a
                               # request rides out on a peer still up, back in the queue each time, before it is answered 503
EMBED_RETRY = 60               # seconds between requests for the same missing embeddings on a peer
EMBED_ROUTE = '/hub/peer/ensure-embeddings'
CONNECT = 3                    # seconds to connect to a peer
WAKE = threading.Event()       # a request to a peer failed: look again at once
LISTEN = {'words': None}       # in the door: what its listener for peers does now, in words (gateway.listen_link)
_cache = {}


def _sh(cmd, timeout=5):
    try: return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except (OSError, subprocess.SubprocessError): return ''


def _every(key, seconds, fn):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < seconds: return hit[1]
    val = fn(); _cache[key] = (time.time(), val)
    return val


# ---------------------------------------------------------------- the token
def token():
    """The token this Mac shares with its peers, or None when there is none (or it is too short to be one)."""
    try: s = open(TOKEN_FILE).read().strip()
    except OSError: return None
    return s if len(s) >= 32 and not re.search(r'\s', s) else None


def token_problem():
    """Why this Mac's token cannot be used, in words, or None."""
    try: st = os.stat(TOKEN_FILE)
    except OSError: return f'peer-token missing ({TOKEN_FILE}): run `localmodels peer token`'
    if st.st_mode & 0o077: return f'peer-token is readable by other users (mode {oct(st.st_mode & 0o777)}): chmod 600 "{TOKEN_FILE}"'
    if not token(): return f'peer-token invalid: needs at least 32 characters, no whitespace ({TOKEN_FILE})'
    return None


def make_token():
    """Make the token file (64 hex characters, mode 0600) if there is none. -> whether it was made now."""
    if token(): return False
    os.makedirs(os.path.dirname(TOKEN_FILE), exist_ok=True)
    tmp = f'{TOKEN_FILE}.{os.getpid()}.tmp'
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f: f.write(secrets.token_hex(32) + '\n')
    os.replace(tmp, TOKEN_FILE)
    return True


def token_ok(given):
    """Whether a request carries this Mac's token (compared in constant time). False when this Mac has none, or when its
    file can be read by other users."""
    want = token()
    if not want or not given or token_problem(): return False
    return hmac.compare_digest(want.encode(), str(given).strip().encode())


# ---------------------------------------------------------------- the settings
def me():
    """This Mac's name as its peers show it: "name" in the settings, else its short host name."""
    n = llmshare.clean(llmshare.settings().get('name'), 40)
    if n and NAME.match(n): return n
    h = re.sub(r'[^A-Za-z0-9._-]+', '-', socket.gethostname().split('.')[0])[:40].strip('-')
    return h or 'this-mac'


def parse_url(u):
    """'http://192.168.213.2:1235' or '192.168.213.2' -> (url, host, port), or None when it is not an http address."""
    u = str(u or '').strip()
    if not u: return None
    if '://' not in u:
        if u.count(':') > 1 and not u.startswith('['): u = f'[{u}]'           # a bare IPv6 address
        u = 'http://' + u
    p = urllib.parse.urlsplit(u)
    if p.scheme != 'http' or not p.hostname: return None
    try: port = p.port or llmshare.HUB_PORT
    except ValueError: return None
    host = p.hostname
    return (f"http://{('[' + host + ']') if ':' in host else host}:{port}", host, port)


def configured():
    """The peers in this Mac's settings, in their order: {name: {url, host, port}}. An entry that is not a plain name with
    an http address is left out (problems() says so)."""
    raw = llmshare.settings().get('peers')
    out = {}
    if not isinstance(raw, dict): return out
    for name, p in raw.items():
        if not NAME.match(str(name)): continue
        u = parse_url(p.get('url') or p.get('address') if isinstance(p, dict) else p)
        if u: out[name] = dict(url=u[0], host=u[1], port=u[2])
    return out


def problems():
    """What is wrong with the peers in the settings, in words: [] when nothing is."""
    raw, out = llmshare.settings().get('peers'), []
    if raw is None: return out
    if not isinstance(raw, dict): return ['settings: "peers" must be an object: {"<name>": {"url": "http://<address>:1235"}}']
    for name, p in raw.items():
        u = parse_url(p.get('url') or p.get('address') if isinstance(p, dict) else p)
        if not NAME.match(str(name)): out.append(f'peer name {name!r} invalid: allowed characters are letters, digits, ".", "_", "-"')
        elif not u: out.append(f'peer {name}: {p!r} is not an http URL')
        elif address_words(u[1]): out.append(f'peer {name}: {address_words(u[1])}')
    return out


def serving():
    """This Mac as a peer: {address, port} from "serve" in its settings, or None (it listens on this Mac only)."""
    s = llmshare.settings().get('serve')
    if not isinstance(s, dict) or not s.get('address'): return None
    addr = str(s['address']).strip().strip('[]')
    try: port = int(s.get('port') or llmshare.HUB_PORT)
    except (TypeError, ValueError): port = llmshare.HUB_PORT
    return dict(address=addr, port=port)


def serve_problem(address):
    """Why this Mac will not listen for peers on `serve`'s address, or None: it must be one address of this Mac, so the
    listener is bound to its interface; 0.0.0.0 or :: would listen on every interface, Wi-Fi included."""
    a = str(address or '').strip('[]')
    try: ip = ipaddress.ip_address(a.split('%')[0])
    except ValueError: return f'serve address {a!r} is not an IP address: give the Thunderbolt Bridge address of this Mac'
    if ip.is_unspecified: return f'serve address {a} listens on every interface: give the Thunderbolt Bridge address of this Mac'
    if '%' in a and not ip.is_link_local: return f'serve address {a} is not link-local: a scoped peer listener must use the direct link'
    return None


def cid(model, peer):
    """The copy id the door gives a family on a peer: '<family> on <peer>'."""
    return f'{model}{ON}{peer}'


def split(c):
    """'<family> on <peer>' -> (family, peer); a local id -> (id, None)."""
    s = str(c or '')
    if ON in s:
        m, p = s.split(ON, 1)
        return m, p
    return s, None


def loopback(host):
    try: return ipaddress.ip_address(str(host).split('%')[0]).is_loopback
    except ValueError: return str(host).lower() == 'localhost'


# ---------------------------------------------------------------- the network
def interfaces(text=None, ipv6=False):
    """{interface: [(address, prefix length)]} from ifconfig, for IPv4 by default or IPv6."""
    text = _sh(['ifconfig']) if text is None else text
    out, cur = {}, None
    for line in text.split('\n'):
        m = re.match(r'^([A-Za-z0-9]+): flags=', line)
        if m: cur = m.group(1); out.setdefault(cur, []); continue
        if ipv6:
            m = re.match(r'^\s+inet6 ([\da-fA-F:]+)(?:%\S+)? prefixlen (\d+)', line)
            if m and cur: out[cur].append((m.group(1), int(m.group(2))))
        else:
            m = re.match(r'^\s+inet (\d+\.\d+\.\d+\.\d+) netmask (0x[0-9a-fA-F]+)', line)
            if m and cur: out[cur].append((m.group(1), bin(int(m.group(2), 16)).count('1')))
    return {k: v for k, v in out.items() if v}


def interface_of(address, text=None):
    """The interface that holds this address (an IPv6 one names it: fe80::1%bridge0), or None."""
    address = str(address)
    if '%' in address: return address.split('%', 1)[1]
    try: ip = ipaddress.ip_address(address)
    except ValueError: return None
    for name, addrs in interfaces(text, ipv6=ip.version == 6).items():
        if any(ipaddress.ip_address(a) == ip for a, _ in addrs): return name
    return None


def on_link(host, text=None):
    """Where a peer is reached: (interface, this Mac's address there, the peer's address) when the peer's IPv4 address,
    or one its name resolves to, is on the subnet of one of this Mac's interfaces (a direct link, no router); else
    (None, words, None), and nothing is sent to it. With the Thunderbolt cable out the bridge has no address, and the
    peer's address would take the default route to whatever answers there. A loopback peer is on lo0; an IPv6 link-local
    address names its interface (fe80::2%bridge0)."""
    h = str(host or '').strip('[]')
    if loopback(h): return 'lo0', None, h
    if '%' in h:
        # A zone identifies an interface; it does not make a routed/global address a direct peer. Only IPv6
        # link-local addresses have meaningful interface scope here, and the zone must hold such an address of this Mac.
        base, _, iface = h.partition('%')
        try: ip = ipaddress.ip_address(base)
        except ValueError: ip = None
        if ip is None or ip.version != 6 or not ip.is_link_local or not re.fullmatch(r'[A-Za-z0-9._-]+', iface or ''):
            return None, f'{h} is not an IPv6 link-local address with a valid interface zone: nothing is sent to it', None
        local = (interfaces(text, ipv6=True) if text is not None else interfaces(ipv6=True)).get(iface, [])
        if not any(ip in ipaddress.ip_network(f'{a}/{n}', strict=False) for a, n in local):
            return None, f'{iface} has no IPv6 link-local address for {h}: nothing is sent to it', None
        return iface, None, h
    try: ips = [ipaddress.ip_address(h)]
    except ValueError:
        try: ips = [ipaddress.ip_address(a[4][0]) for a in socket.getaddrinfo(h, None, socket.AF_INET, socket.SOCK_STREAM)]
        except (OSError, UnicodeError, ValueError): ips = []
    ifs = interfaces(text) if text is not None else _every('interfaces', 2, interfaces)
    for ip in ips:
        for name, addrs in ifs.items():
            for a, n in addrs:
                if ip.version == 4 and str(ip) != a and ip in ipaddress.ip_network(f'{a}/{n}', strict=False): return name, a, str(ip)
    return None, (f"{h} is not on a subnet of this Mac's interfaces (Thunderbolt cable out, the bridge without its static address, "
                  'or a routed address): nothing is sent to it'), None


def bind_interface(sock, iface):
    """Restrict a peer socket to its interface before accepting or sending any requests."""
    idx = socket.if_nametoindex(iface)
    if sock.family == socket.AF_INET6: sock.setsockopt(socket.IPPROTO_IPV6, getattr(socket, 'IPV6_BOUND_IF', 125), idx)
    else: sock.setsockopt(socket.IPPROTO_IP, getattr(socket, 'IP_BOUND_IF', 25), idx)


class LinkConnection(http.client.HTTPConnection):
    """An HTTP connection to a peer's door that leaves only through the interface the peer is on (IP_BOUND_IF, from this
    Mac's address there), so with the link down nothing takes another route; with no such interface it is never opened
    (ENETUNREACH). http.client follows no redirect and reads no proxy from the environment."""
    def connect(self):
        iface, src, addr = on_link(self.host)
        if not iface: raise OSError(errno.ENETUNREACH, src)
        fam = socket.AF_INET6 if ':' in addr else socket.AF_INET
        info = socket.getaddrinfo(addr, self.port, fam, socket.SOCK_STREAM)[0]
        s = socket.socket(info[0], info[1], info[2])
        try:
            bind_interface(s, iface)
            if src: s.bind((src, 0))
            s.settimeout(self.timeout)
            s.connect(info[4])
        except OSError: s.close(); raise
        self.sock = s


def fetch(url, path, headers, timeout=CONNECT, method='GET', body=None):
    """GET (or POST `body`) a path on a peer's door over a LinkConnection. -> (status, body); OSError when the peer cannot
    be reached."""
    u = urllib.parse.urlsplit(url)
    c = LinkConnection(u.hostname, u.port or 80, timeout=timeout)
    try:
        c.request(method, path, body=body, headers=dict(headers, **({'Content-Type': 'application/json'} if body is not None else {})))
        r = c.getresponse()
        return r.status, r.read(4_000_000)
    finally: c.close()


def ports(text=None):
    """{device: its hardware port's name} (Wi-Fi, Thunderbolt Bridge, Ethernet Adapter (en7), ...), from networksetup."""
    text = _sh(['networksetup', '-listallhardwareports']) if text is None else text
    out, port = {}, None
    for line in text.split('\n'):
        if line.startswith('Hardware Port: '): port = line[15:].strip()
        elif line.startswith('Device: ') and port: out[line[8:].strip()] = port; port = None
    return out


def route_interface(text):
    """The interface in `route -n get <host>`'s answer, or None."""
    m = re.search(r'^\s*interface: (\S+)', text or '', re.M)
    return m.group(1) if m else None


def route_of(host):
    """(the interface the route to this host takes, its port's name), or (None, None) when there is no route."""
    if loopback(host): return 'lo0', 'Loopback'
    iface = route_interface(_sh(['route', '-n', 'get', str(host).split('%')[0]]))
    names = _every('ports', 600, ports)
    return iface, names.get(iface) if iface else None


def bridge(iface, names=None):
    return (names or {}).get(iface) == 'Thunderbolt Bridge' or (iface or '').startswith('bridge')


def route_words(iface, names):
    """Words when the route to a peer does not take the Thunderbolt Bridge, else None."""
    if not iface or bridge(iface, names) or iface.startswith('lo'): return None
    port = names.get(iface)
    over = f'{port}' if port and iface in port else f'{port} ({iface})' if port else iface
    return (f'route to peer egresses via {over}, not the Thunderbolt Bridge: assign static IPv4 addresses to the Thunderbolt '
            'Bridge on both hosts, in a dedicated subnet (GUIDE.md, Peers)')


def address_words(addr):
    """Words when an address will not stay put, else None."""
    a = str(addr or '')
    if a.startswith('169.254.'):
        return (f'{a} is IPv4 link-local: reassigned on reboot and may route via the slower virtual Ethernet interface; '
                'assign a static address to the Thunderbolt Bridge on both hosts (GUIDE.md, Peers)')
    if a.lower().startswith('fe80:') and '%' not in a: return f'{a} is IPv6 link-local and needs a zone index: {a}%bridge0'
    return None


def reach_words(e):
    """Why this host could not reach a peer: the errno, and what it usually means."""
    r = getattr(e, 'reason', None)
    e = r if isinstance(r, BaseException) else e
    n = getattr(e, 'errno', None)
    if isinstance(e, ConnectionRefusedError) or n == errno.ECONNREFUSED:
        return "ECONNREFUSED: peer gateway not listening on the link (check its hub is running and `localmodels peer serve` is set on it)"
    if n == errno.EHOSTUNREACH:
        return ("EHOSTUNREACH: if the link is up and `localmodels peer test` connects from a terminal, macOS Local Network "
                "privacy is blocking the gateway (a LaunchAgent): System Settings → Privacy & Security → Local Network → enable Python (python3)")
    if n == errno.EHOSTDOWN: return 'EHOSTDOWN: peer not on the link (asleep, or cable disconnected)'
    if n == errno.ENETUNREACH: return "ENETUNREACH: no route to the peer's subnet (Thunderbolt Bridge down, or static address missing)"
    if isinstance(e, (socket.timeout, TimeoutError)) or n == errno.ETIMEDOUT: return 'ETIMEDOUT: no response (peer asleep or overloaded, or cable disconnected)'
    if isinstance(e, (ConnectionResetError, BrokenPipeError)): return 'connection reset by peer'
    return f'{type(e).__name__}: {e}'


# ---------------------------------------------------------------- a model's identity across Macs
def definition(key):
    """A digest of a model's definition in LM Studio (model.yaml and manifest.json under ~/.lmstudio/hub/models/<key>/),
    or None when it has none (weights alone, or a model that is not from LM Studio's catalog)."""
    key = str(key or '')
    if not key or '..' in key.split('/') or key.startswith('/'): return None
    d = os.path.join(LMSTUDIO_HOME, 'hub', 'models', *key.split('/'))
    stamp = []
    for name in ('model.yaml', 'manifest.json'):
        try: stamp.append((name, os.path.getmtime(os.path.join(d, name)), os.path.getsize(os.path.join(d, name))))
        except OSError: pass
    if not stamp: return None
    hit = _cache.get(('def', d))
    if hit and hit[0] == stamp: return hit[1]
    h = hashlib.sha1()
    for name, _, _ in stamp:
        h.update(name.encode())
        try: h.update(open(os.path.join(d, name), 'rb').read())
        except OSError: pass
    _cache[('def', d)] = (stamp, h.hexdigest()[:12])
    return h.hexdigest()[:12]


def fingerprint(row):
    """What names a loaded model, from its row in the listing: {variant, bytes, format, definition}."""
    return dict(variant=row.get('variant') or row.get('key'), bytes=row.get('bytes'), format=row.get('format'), definition=definition(row.get('key')))


def family_fingerprints(rows):
    """Choose the base instance before excluding draining or unavailable replicas. Listing order can change on reload."""
    return {base: fingerprint(row) for base, row in llmshare.family_heads(rows).items()}


def _local_identity(fam):
    return family_fingerprints(r for r in llmshare.listed() if llmshare.family(r['id']) == fam).get(fam)


def _offered(peer, fam):
    return (((peer.report or {}).get('families') or {}).get(fam) or {}).get('fingerprint')


def offer_pin(fp):
    """Bind an ordinary linked request to the model the peer advertised at admission."""
    return hashlib.sha256(json.dumps(fp, sort_keys=True).encode()).hexdigest()


def match(mine, theirs, pinned=None):
    """Whether a peer's copy of a family is the same model as this Mac's. mine: this Mac's fingerprint (live, or the last
    seen), None when this Mac has never seen the family loaded; pinned: the variant the settings name, if any.
    -> (True, None) or (False, words)."""
    if not isinstance(theirs, dict): return False, 'peer reported no fingerprint'
    if pinned and theirs.get('variant') != pinned: return False, f"variant mismatch: peer {theirs.get('variant')}, pinned {pinned}"
    if mine is None:
        if pinned: return True, None
        return False, ('no local fingerprint to check against (family never loaded on this host): load it locally once, '
                       'or pin the variant in settings ("variant": "<key>@<quantization>")')
    if theirs.get('variant') != mine.get('variant'): return False, f"variant mismatch: peer {theirs.get('variant')}, local {mine.get('variant')}"
    if theirs.get('format') != mine.get('format'): return False, f"format mismatch: peer {theirs.get('format')}, local {mine.get('format')}"
    if theirs.get('bytes') != mine.get('bytes'): return False, f"weights size mismatch: peer {theirs.get('bytes')} B, local {mine.get('bytes')} B"
    if theirs.get('definition') != mine.get('definition'):
        if not theirs.get('definition'):
            return False, ('model definition (model.yaml) missing on peer: run `localmodels peer copy-model '
                           f"{(mine.get('variant') or '').split('@')[0]} <user@peer>` with LM Studio closed there, then reload it")
        if not mine.get('definition'): return False, 'model definition (model.yaml) missing on this host; present on peer'
        return False, 'model definition (model.yaml) differs: prompt template or sampling config mismatch'
    return True, None


def lmstudio_settings():
    """LM Studio's own settings on this Mac (~/.lmstudio/settings.json), or {}."""
    try: d = json.load(open(os.path.join(LMSTUDIO_HOME, 'settings.json')))
    except (OSError, ValueError): return {}
    return d if isinstance(d, dict) else {}


def guardrail_mode():
    """LM Studio's model-loading guardrail on this Mac: 'off', 'relaxed', 'high', 'custom'... ('' when unknown). Only
    'off' lets `lms load` through for a model that nearly fills the GPU (alwaysAllowLoadAnyway does not reach the CLI)."""
    g = lmstudio_settings().get('modelLoadingGuardrails')
    return str(g.get('mode') or '').lower() if isinstance(g, dict) else ''


# ---------------------------------------------------------------- copying a model to a peer
def _records(doc):
    """LM Studio's model-data.json (a superjson Map: {"json": [[key, value], ...], "meta": {"values": ["map", {"<i>.1.<path>":
    ["undefined"]}]}}) -> (entries, {index: {"1.<path>": annotation}}, the rest of meta)."""
    if not isinstance(doc, dict) or not isinstance(doc.get('json'), list): return [], {}, {}
    entries = [list(e) for e in doc['json'] if isinstance(e, list) and len(e) == 2]
    meta = dict(doc.get('meta') or {}) if isinstance(doc.get('meta'), dict) else {}
    v = meta.pop('values', None)
    notes = {}
    for path, a in (v[1].items() if isinstance(v, list) and len(v) == 2 and isinstance(v[1], dict) else ()):
        i, _, rest = path.partition('.')
        if i.isdigit(): notes.setdefault(int(i), {})[rest] = a
    return entries, notes, meta


def _doc(entries, notes, meta):
    flat = {f'{i}.{rest}': a for i, ns in sorted(notes.items()) for rest, a in sorted(ns.items())}
    return dict(json=entries, meta=dict(meta, values=['map', flat] if flat else ['map']))


def _source_component(value):
    """One safe Hugging Face user/repository path component from an untrusted model manifest."""
    return (isinstance(value, str) and value not in ('', '.', '..') and os.path.basename(value) == value
            and '/' not in value and '\\' not in value and not re.search(r'[\x00-\x1f\x7f]', value))


def copy_plan(key, variant=None):
    """What makes a catalog model the same on another Mac as here, as LM Studio keeps it: its definition folder
    (~/.lmstudio/hub/models/<key>/), the downloaded weights folder of its variant, its two records in
    .internal/model-data.json (the catalog model, transitive false; the weights folder, transitive true, its source.file
    undefined) and its default load settings (.internal/user-concrete-model-default-config/<key>.json). Copying the
    definition alone leaves LM Studio listing the model twice. -> {key, definition, weights, weights_key, records:
    [[key, value, notes]], config, bytes}; ValueError with words when it cannot be planned."""
    key = str(key or '')
    if not key or '..' in key.split('/') or key.startswith('/'): raise ValueError(f'{key!r} is not a model key')
    defn = os.path.join(LMSTUDIO_HOME, 'hub', 'models', *key.split('/'))
    try: man = json.load(open(os.path.join(defn, 'manifest.json')))
    except (OSError, ValueError): raise ValueError(f"{key}: no model definition at {defn}/manifest.json (copy-model supports LM Studio catalog models only)")
    srcs = [(s.get('user'), s.get('repo')) for dep in (man.get('dependencies') or []) if isinstance(dep, dict) for s in (dep.get('sources') or [])
            if isinstance(s, dict) and s.get('type') == 'huggingface' and s.get('user') and s.get('repo')]
    if any(not _source_component(u) or not _source_component(r) for u, r in srcs):
        raise ValueError(f'{key}: model manifest contains an unsafe weights source path')
    downloads = os.path.realpath(os.path.expanduser(lmstudio_settings().get('downloadsFolder') or os.path.join(LMSTUDIO_HOME, 'models')))
    have = [(u, r) for u, r in srcs if os.path.isdir(os.path.join(downloads, u, r))]
    quant = str(variant or '').partition('@')[2].lower()
    pick = [x for x in have if quant and quant in x[1].lower()] or have
    if len(pick) != 1:
        raise ValueError(f'{key}: ' + ('no weights downloaded on this host' if not pick else
                                       'multiple variants downloaded (' + ', '.join(f'{u}/{r}' for u, r in pick) + '): pin the variant in settings'))
    u, r = pick[0]
    wkey, weights = f'{u}/{r}', os.path.realpath(os.path.join(downloads, u, r))
    if os.path.commonpath([downloads, weights]) != downloads:
        raise ValueError(f'{key}: weights source escapes the LM Studio downloads folder')
    try: doc = json.load(open(os.path.join(LMSTUDIO_HOME, '.internal', 'model-data.json')))
    except (OSError, ValueError): doc = None
    entries, notes, _ = _records(doc)
    recs = []
    for k in (key, wkey):                                 # LM Studio's own records, as it wrote them here
        i = next((i for i, e in enumerate(entries) if str(e[0]).lower() == k.lower()), None)
        if i is None or not isinstance(entries[i][1], dict):
            raise ValueError(f"{k}: no record in LM Studio's model-data.json on this host: load {key} in LM Studio once, then retry")
        recs.append([entries[i][0], entries[i][1], notes.get(i, {})])
    cfg = os.path.join(LMSTUDIO_HOME, '.internal', 'user-concrete-model-default-config', *key.split('/')) + '.json'
    size = sum(os.path.getsize(os.path.join(d, f)) for d, _, fs in os.walk(weights) for f in fs)
    return dict(key=key, definition=defn, weights=weights, weights_key=wkey, records=recs, config=cfg if os.path.exists(cfg) else None, bytes=size)


def merge_records(doc, records):
    """A peer's model-data.json with these records in it: one already there keeps its place and its own fields, with this
    Mac's source and transitive; a new one is added at the end, without this Mac's load times; each record's undefined
    fields are marked at its own place, and the peer's other records and marks are kept as they are."""
    entries, notes, meta = _records(doc)
    for k, value, ann in records:
        i = next((i for i, e in enumerate(entries) if str(e[0]).lower() == str(k).lower()), None)
        if i is None:
            i = len(entries)
            entries.append([k, {f: v for f, v in value.items() if f not in ('lastLoadedTimestamp', 'lastAttemptedToLoadTimestamp')}])
        else: entries[i][1] = dict(entries[i][1] if isinstance(entries[i][1], dict) else {}, source=value.get('source'), transitive=value.get('transitive'))
        notes[i] = {rest: a for rest, a in (notes.get(i) or {}).items() if not rest.startswith('1.source.')}
        notes[i].update(ann)
        if not notes[i]: notes.pop(i)
    return _doc(entries, notes, meta)


def remote(target, script, data=None, timeout=60):
    """Run a shell script on a peer over SSH (its key, no password prompt), with no target that SSH could read as an option."""
    if not isinstance(target, str) or target.startswith('-') or not SSH_TARGET.fullmatch(target): return 255, 'invalid SSH target'
    try:
        r = subprocess.run(['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8', target, script], input=data, capture_output=True, timeout=timeout)
        return r.returncode, (r.stdout + r.stderr).decode('utf-8', 'replace')
    except (OSError, subprocess.SubprocessError) as e: return 255, str(e)


def send(src, target, dest):
    """Copy a folder to a peer over SSH (rsync: files already there with the same size and time are skipped). -> (code, words)."""
    if not isinstance(target, str) or target.startswith('-') or not SSH_TARGET.fullmatch(target): return 255, 'invalid SSH target'
    try:
        r = subprocess.run(['rsync', '-a', '-e', 'ssh -o BatchMode=yes', src.rstrip('/') + '/', f'{target}:' + shlex.quote(dest.rstrip('/') + '/')],
                           capture_output=True, timeout=6 * 3600)
        return r.returncode, (r.stdout + r.stderr).decode('utf-8', 'replace')
    except (OSError, subprocess.SubprocessError) as e: return 255, str(e)


# ---------------------------------------------------------------- the peer's side: what it tells a front
def usable_copy(copy):
    return (isinstance(copy, dict) and copy.get('state') != 'LOADING'
            and not any(copy.get(k) for k in ('down', 'draining', 'stalled', 'mismatch')))


def capacity_for(fam, front):
    """How many requests a front may have in flight on a peer for one family: its slots, less those busy with other work
    (its own programs', other fronts'). fam: the family as report() gives it."""
    try:
        slots, busy = int(fam.get('slots') or 0), int(fam.get('busy') or 0)
        if slots <= 0: return 0
        mine = max(0, int((fam.get('answering') or {}).get(front) or 0))
        usable = fam.get('answering_usable')
        # Counted locks include requests finishing on unavailable copies. They occupy none of the reported slots.
        if isinstance(usable, dict):
            on_usable = min(mine, max(0, int(usable.get(front) or 0)))
            finishing_elsewhere = mine - on_usable
            return finishing_elsewhere + max(0, slots - max(0, busy - on_usable))
    except (AttributeError, TypeError, ValueError): return 0
    return max(0, slots - max(0, busy - mine))


def report(front=None):
    """This Mac as a peer sees itself (GET /hub/peer): {name, version, time, maintenance, listing_ok, families: {id:
    {copies, slots, busy, answering: {front: n}, holders: {project: n}, fingerprint, in_settings, ctx: {budget, load, by:
    {front: tokens}}}}, keeper, memory, soc, cpu: {at, busy, saturated, since} (routing.py), claims (claims.for_peer)}: ctx is the context its usable copies may hold in flight (admission.budget), what they hold,
    and how much of it each front sent, so a front sends only what fits. Never content."""
    from . import admission, claims, crashes, models, recycle
    (rows, listing_ok), busy, fams = llmshare.loaded(sure=True), llmshare.busy_slots(), {}
    draining, stalled, conf = recycle.draining(), crashes.stalled_copies(), llmshare.settings().get('families') or {}
    marks = llmshare.inflight()
    loads = admission.in_flight(marks)
    usable_ids = collections.defaultdict(set)
    heads = llmshare.family_heads(rows)
    identities = {base: fingerprint(r) for base, r in heads.items()}
    for r in rows:
        base = llmshare.family(r['id'])
        kind = 'embedding' if r.get('type') == 'embedding' or llmshare.embedding(base, conf) else 'llm'
        f = fams.setdefault(base, dict(kind=kind, copies=[], slots=0, busy=0, answering=collections.Counter(), answering_usable=collections.Counter(),
                                       holders=collections.Counter(), fingerprint=identities[base], in_settings=base in conf,
                                       ctx=dict(budget=0, load=0, by=collections.Counter())))
        down = r['id'] in crashes.down_copies(base)
        n = busy.get(llmshare._safe(r['id']), 0)
        b = admission.budget(r['id'])
        copy = dict(id=r['id'], parallel=r.get('parallel') or 1, context=r.get('context'), state=r['state'], busy=n,
                    down=down, draining=r['id'] in draining, stalled=r['id'] in stalled, ctx=loads.get(r['id'], 0), budget=b)
        copy['fingerprint'] = fingerprint(r)
        if not llmshare.same_model(r, heads[base]) or copy['fingerprint'] != f['fingerprint']: copy['mismatch'] = True
        f['copies'].append(copy)
        if usable_copy(copy):
            usable_ids[base].add(r['id'])
            f['slots'] += max(1, r.get('parallel') or 1); f['busy'] += n
            f['ctx']['budget'] += b; f['ctx']['load'] += loads.get(r['id'], 0)
    for m in marks:
        if m.get('state') != 'answering': continue
        f = fams.get(llmshare.family(m.get('copy') or m.get('model')))
        if not f: continue
        if m.get('from'):
            f['answering'][m['from']] += 1
            if m.get('copy') in usable_ids.get(llmshare.family(m.get('copy')), set()):
                f['answering_usable'][m['from']] += 1
                f['ctx']['by'][m['from']] += int(m.get('ctx') or 0)
        f['holders'][m.get('project') or '?'] += 1
    for f in fams.values():
        f['ctx']['by'] = dict(f['ctx']['by'])
        f['answering'] = dict(f['answering']); f['answering_usable'] = dict(f['answering_usable'])
    keeper = dict(gpu=models.gpu(), warnings=[])
    for base, f in fams.items():
        size = (f['fingerprint'] or {}).get('bytes')
        w = models.gpu_words(keeper['gpu'], size / 2**30) if size else None
        if w: keeper['warnings'].append(f'{base}: {w}')
        b = crashes.load_blocked(base, models.conditions())
        if b: keeper['warnings'].append(f'{base}: {b}')
        elif size:
            w = models.guardrail_words(keeper['gpu'], size / 2**30, guardrail_mode())
            if w: keeper['warnings'].append(f'{base}: {w}')
    for base, w in recycle.held_back().items(): keeper['warnings'].append(f'{base}: {w}')
    from . import dash, routing
    sample = admission.host_sample()
    cpu = {k: v for k, v in routing.here().items() if k in ('at', 'busy', 'saturated', 'since')} or None   # a front passes over a saturated peer
    mem = dict(used=round(sample['used'], 1), total=round(sample['total'], 1), at=sample['at']) if sample else None
    try: chip = {k: v for k, v in dash.every('soc', 2, dash.soc).items() if k != 'cpu'}   # the front shows this host's chip at work
    except Exception as e: chip = None; errors.record('peer report: soc', e)
    return dict(hub='local-models', version=VERSION, batch_inference=1, batch_context=1, ensure_embeddings=1, name=me(), time=round(time.time(), 1), maintenance=maint.view(), switching=maint.switching(),
                listing_ok=listing_ok, families={b: dict(f, answering=dict(f['answering']), holders=dict(f['holders'])) for b, f in fams.items()},
                conversation_host=ownership.host(), keeper=keeper, memory=mem, soc=chip, cpu=cpu, claims=claims.for_peer())


# ---------------------------------------------------------------- the front's side: the link
class Peer:
    """One peer as this Mac's door sees it."""
    def __init__(self, name):
        self.name, self.url, self.host = name, None, None
        self.state, self.why = 'new', 'not polled yet'
        self.fails, self.next_at, self.seen_at, self.rtt = 0, 0.0, 0.0, None
        self.refused_token, self.refused_at, self.tries_refused = None, 0.0, 0
        self.report, self.route, self.route_at = None, (None, None), 0.0
        self.strikes = []                               # when requests failed there though the peer looked up
        self.since = time.time()                        # when it came into its state (link-events.jsonl has each change)
        self.cap = {}                                   # family -> how many this Mac (all its gateways) may have there, from the last look
        self.ctx = {}                                   # family -> (its context budget, what others hold there), from the last look
        self.match = {}                                 # family -> (True, None) or (False, words)
        self.first = {}                                 # family -> the slots of the peer's first copy (filled before a second copy anywhere)
        self.embedding_request, self.embedding_retry, self.embedding_note = (), 0.0, None


class Link:
    """This Mac's gateways and their peers: who is up, which families match, how many each may take now. One gateway, the
    holder of the peer-poller role (leader), looks at the peers and writes link.json; the others follow it from that file.
    The slots held on a peer are counted lock files shared by every gateway here (llmshare.Counted)."""
    def __init__(self):
        self.lock, self.peers, self.order, self.mine, self.wrote = threading.RLock(), {}, [], {}, 0.0
        self.leader = True               # a gateway that runs alone leads; a worker follows until it holds the peer-poller role
        self.followed, self.checked, self._held = None, 0.0, {}
        try: self.mine = (json.load(open(STATE)).get('mine') or {}) if os.path.exists(STATE) else {}
        except (OSError, ValueError): self.mine = {}

    def held(self, name, fam):
        """How many requests this Mac's gateways have on a peer's family now (its counted lock files; cached 0.1 s)."""
        k, now = (name, fam), time.time()
        hit = self._held.get(k)
        if hit and now - hit[0] < 0.1: return hit[1]
        n = llmshare.Counted(name, fam).held()
        self._held[k] = (now, n)
        return n

    def follow(self):
        """A follower takes the leader's look from link.json when it changed (checked at most every 0.5 s): each peer's
        state, address, caps, matches and first-instance slots, in order. A cap it lowered itself lasts until then."""
        if self.leader: return
        now = time.time()
        if now - self.checked < 0.5: return
        self.checked = now
        try: m = os.path.getmtime(STATE)
        except OSError: return
        if m == self.followed: return
        try: d = json.load(open(STATE))
        except (OSError, ValueError): return
        self.followed, conf = m, configured()
        with self.lock:
            peers_, order = {}, []
            for e in d.get('peers') or []:
                name = e.get('name') if isinstance(e, dict) else None
                if not name or name not in conf: continue
                p = self.peers.get(name) or Peer(name)
                p.url, p.host = conf[name]['url'], conf[name]['host']
                p.state, p.why = e.get('state') or 'new', e.get('why')
                fams = {b: f for b, f in (e.get('families') or {}).items() if isinstance(f, dict)}
                p.report = e
                p.cap = {b: int(f.get('cap') or 0) for b, f in fams.items()}
                p.match = {b: (bool(f.get('match')), f.get('why')) for b, f in fams.items()}
                p.first = {b: int(f.get('first') or 0) for b, f in fams.items()}
                p.ctx = {b: (int(f['ctx'][0]), int(f['ctx'][1])) for b, f in fams.items()          # the room it reported (ctx_fits)
                         if isinstance(f.get('ctx'), list) and len(f['ctx']) == 2}
                p.seen_at = float(e.get('seen') or 0)
                if e.get('since'): p.since = float(e['since'])
                peers_[name] = p; order.append(name)
            self.peers, self.order = peers_, order

    def sync(self):
        """Peers added to or taken out of the settings since the last look."""
        conf = configured()
        with self.lock:
            for name in [n for n in self.peers if n not in conf]: del self.peers[name]
            for name, c in conf.items():
                p = self.peers.setdefault(name, Peer(name))
                if p.url != c['url']: p.url, p.host, p.state, p.next_at, p.route_at = c['url'], c['host'], 'new', 0.0, 0.0
            self.order = list(conf)
        return conf

    def poll(self, force=False):
        """Look at every peer that is due (force: all of them now), then write link.json."""
        had = bool(self.peers)
        self.sync()
        self._mine()
        tok, looked = token(), False
        for name in list(self.order):
            p = self.peers.get(name)
            if not p: continue
            now = time.time()
            if not force:
                if p.state == 'refused' and tok == p.refused_token and now - p.refused_at < REFUSED_AGAIN: continue
                if p.state != 'refused' and now < p.next_at: continue
            was = p.state
            try: self._look(p, tok)
            except Exception as e:                       # one peer's look never stops the others' or link.json
                errors.record(f'peer poller: {name}', e); self._down(p, f'look failed: {type(e).__name__}: {e}')
            self._changed(p, was)
            looked = True
        if (self.peers or had or os.path.exists(STATE)) and (looked or force or time.time() - self.wrote > WRITE_EVERY): self.write()

    def _look(self, p, tok):
        t0 = time.time()
        if not tok:
            with self.lock: p.state, p.why, p.refused_token, p.refused_at = 'refused', token_problem() or 'no peer-token on this host', tok, t0
            p.tries_refused += 1; return
        iface, why, _ = on_link(p.host)
        if not iface: return self._down(p, why)                 # the token goes nowhere but the link
        try:
            code, data = fetch(p.url, '/hub/peer', {'X-Hub-Token': tok, 'X-Hub-From': me()})
            if code in (401, 403):
                with self.lock: p.state, p.why, p.refused_token, p.refused_at = 'refused', f'auth failed (HTTP {code}): peer-token mismatch; both hosts need the same peer-token', tok, t0
                p.tries_refused += 1; return
            if code != 200: return self._down(p, f'peer gateway returned HTTP {code}')
            rep = json.loads(data)
            if not isinstance(rep, dict) or rep.get('hub') != 'local-models': raise ValueError('response is not a local-models hub report')
        except OSError as e: return self._down(p, reach_words(e))
        except (ValueError, http.client.HTTPException) as e: return self._down(p, f'invalid poll response ({type(e).__name__}: {e})')
        with self.lock:
            p.rtt, p.report, p.seen_at, p.fails, p.next_at, p.tries_refused = time.time() - t0, rep, time.time(), 0, time.time() + POLL, 0
            m = rep.get('maintenance') or {}
            p.state, p.why = ('maintenance', m.get('words') or 'maintenance window active') if m.get('phase') == 'on' else ('up', None)
            fams, conf, front = rep.get('families') or {}, llmshare.settings().get('families') or {}, me()
            p.cap = {b: capacity_for(f, front) for b, f in fams.items() if isinstance(f, dict)}
            p.ctx = {}
            for b, f in fams.items():
                x = f.get('ctx') if isinstance(f, dict) else None
                if isinstance(x, dict):                  # its budget, and what others than this Mac hold there
                    p.ctx[b] = (int(x.get('budget') or 0), max(0, int(x.get('load') or 0) - int((x.get('by') or {}).get(front) or 0)))
            p.match, p.first = {}, {}
            for b, f in fams.items():
                cs = sorted((c for c in ((f or {}).get('copies') or []) if usable_copy(c)),
                            key=lambda c: (c.get('id') != b, len(str(c.get('id'))), str(c.get('id'))))
                p.first[b] = int(cs[0].get('parallel') or 1) if cs else 0
                if b not in conf: p.match[b] = (False, "not a family in this host's settings"); continue
                if any(c.get('fingerprint') and c['fingerprint'] != f.get('fingerprint') for c in cs):
                    p.match[b] = (False, 'peer is serving different variants of the same family')
                    p.cap[b] = p.first[b] = 0
                    continue
                p.match[b] = match(self.mine.get(b), (f or {}).get('fingerprint'), (conf.get(b) or {}).get('variant'))
        self._ensure_embeddings(p, tok, rep, conf)
        if p.state == 'up' and time.time() - p.route_at > ROUTE_EVERY:
            p.route, p.route_at = route_of(p.host), time.time()

    def _ensure_embeddings(self, p, tok, report, families):
        """In peers-only mode request missing embedding families on each available peer, independently of inference.
        A load refusal must not take the peer's already-serving chat models out of routing."""
        wanted = ()
        if p.state == 'up' and report.get('listing_ok') and maint.peers_only():
            loaded = report.get('families') or {}
            wanted = tuple(sorted(b for b in families if llmshare.embedding(b, families) and b not in loaded))
        with self.lock:
            if not wanted:
                p.embedding_request, p.embedding_note = (), None
                return
            if not report.get('ensure_embeddings'):
                p.embedding_note = 'update the peer hub to load missing embeddings: ' + ', '.join(wanted)
                return
            if wanted == p.embedding_request and time.time() < p.embedding_retry: return
            p.embedding_request, p.embedding_retry = wanted, time.time() + EMBED_RETRY
        try:
            code, data = fetch(p.url, EMBED_ROUTE, {'X-Hub-Token': tok, 'X-Hub-From': me()},
                               method='POST', body=json.dumps(dict(models=wanted)).encode())
            reply = json.loads(data)
            if code != 200: note = f'embedding load request: HTTP {code}'
            else:
                missing = set(reply['unavailable']) & set(wanted)
                note = ('embedding not available on this peer: ' + ', '.join(sorted(missing)) if missing else
                        'embedding load requested: ' + ', '.join(wanted))
        except (OSError, http.client.HTTPException, KeyError, TypeError, ValueError) as e:
            note = f'embedding load request failed: {type(e).__name__}'
        with self.lock:
            if wanted == p.embedding_request: p.embedding_note = note

    def _down(self, p, why):
        with self.lock:
            p.fails += 1
            p.state, p.why = 'down', why
            p.next_at = time.time() + min(BACKOFF_MAX, POLL * 2 ** min(p.fails - 1, 6))   # the exponent bounded: a float overflows past 2**1023
            p.cap = {}

    def _mine(self):
        """This Mac's own fingerprint of each family it has loaded now (the last one seen stands while none is)."""
        self.mine.update(family_fingerprints(llmshare.loaded()))

    # ---- the door's queue asks these
    def replicas(self, model, skip=(), full=False):
        """The copies on peers a request for this family may go to now (each peer is one copy, with the slots it has
        free for this Mac): peers up, the family matched, not skipped for this request. full: also those with no slot
        free for this Mac now (switched off to peers only, a request waits for one there as it would for a slot here)."""
        fam = llmshare.family(model)
        self.follow()
        if not self.peers or fam not in (llmshare.settings().get('families') or {}): return []
        local = _local_identity(fam)
        with self.lock:
            return [cid(fam, n) for n in self.order if n in self.peers and n not in skip and self.peers[n].state == 'up'
                    and (not local or _offered(self.peers[n], fam) == local)
                    and self.peers[n].match.get(fam, (False,))[0] and (self.peers[n].cap.get(fam, 0) > 0 or full and self.peers[n].first.get(fam, 0) > 0)]

    def conversation_host(self, copy):
        _, name = split(copy)
        with self.lock:
            p = self.peers.get(name)
            host = (p.report or {}).get('conversation_host') if p else None
            return host if isinstance(host, str) and re.fullmatch('[0-9a-f]{64}', host) else None

    def up(self, c):
        """Whether the peer of a copy is up at the last look (a request it refused for want of a slot or room leaves it up)."""
        _, name = split(c)
        self.follow()
        with self.lock:
            p = self.peers.get(name)
            return bool(p and p.state == 'up')

    def batch_fingerprint(self, copy, context=0):
        family, name = split(copy)
        with self.lock:
            p = self.peers.get(name)
            report = (p.report or {}) if p else {}
            if report.get('batch_inference') != 1: return None
            f = (report.get('families') or {}).get(family) or {}
            fingerprint = f.get('fingerprint')
            if context and (report.get('batch_context') != 1 or not any(
                    usable_copy(c) and c.get('fingerprint') == fingerprint and (c.get('context') or 0) >= context
                    for c in f.get('copies') or [])): return None
            return fingerprint

    def take(self, c):
        """Hold one of a peer's slots for a request (llmshare.slot_any calls it): never more than the peer offers this
        Mac, counted across all of this Mac's gateways. -> the slot (give it back with give), or None."""
        fam, name = split(c)
        self.follow()
        with self.lock:
            p = self.peers.get(name)
            if not p or p.state != 'up': return None
            cap = p.cap.get(fam, 0)
        h = llmshare.Counted(name, fam).take(cap)
        self._held.pop((name, fam), None)
        return h

    def first_free(self, c):
        """Whether this Mac's requests on a peer's copy still fit in that peer's first copy (a batch fills each Mac's
        first copy before a second copy on any one Mac)."""
        fam, name = split(c)
        self.follow()
        with self.lock:
            p = self.peers.get(name)
            if not p: return False
            limit = min(p.cap.get(fam, 0), p.first.get(fam, 0))
        return self.held(name, fam) < limit

    def cpu(self, c):
        """The CPU reading a peer gave in its last report: {at, busy, saturated, since}, or None (an older hub, or none yet)."""
        _, name = split(c)
        self.follow()
        with self.lock:
            p = self.peers.get(name)
            d = (p.report or {}).get('cpu') if p and p.state == 'up' else None
        return d if isinstance(d, dict) else None

    def give(self, c, h=None):
        fam, name = split(c)
        if h is not None: llmshare.Counted.give(h)
        self._held.pop((name, fam), None)

    def ctx_fits(self, c, load, need):
        """Whether a request of `need` tokens fits the context budget this peer reported for the family, less what others
        held there at the last look; load is this Mac's own context in flight there now (llmshare counts it as requests
        start and end). A peer with nothing in flight, or one that reports no budget (an older hub), takes it; its own
        gateway admits it again either way."""
        fam, name = split(c)
        with self.lock:
            p = self.peers.get(name)
            x = p.ctx.get(fam) if p else None
        if not x: return True
        budget, others = x
        if not budget or others + load <= 0: return True
        return others + load + need <= budget

    def target(self, c):
        """Recheck the offer in case either Mac changed models after the last poll."""
        fam, name = split(c)
        with self.lock:
            p = self.peers.get(name)
            if not p or p.state != 'up' or not p.match.get(fam, (False,))[0]: return None, {}
            fp = _offered(p, fam)
            url = p.url
        local = _local_identity(fam)
        if not fp or (local and fp != local): return None, {}
        return url, {'X-Hub-Token': token() or '', 'X-Hub-From': me(), 'X-Hub-Fingerprint': offer_pin(fp)}

    def failed(self, c, code, words, headers=None):
        """A request sent to a peer got no answer from it (nothing reached the program): mark the peer for what it said.
        code 0: no connection; 401/403: the token; 503 with X-Hub-Maintenance on: its maintenance; else it could not
        take it now (no more is sent there until the next look)."""
        fam, name = split(c)
        hd = {k.lower(): v for k, v in (headers or {}).items()}
        mh = hd.get('x-hub-maintenance') or ''
        if not self.leader:                               # a follower: its own lower cap until the leader's next look, which
            with self.lock:                               # it asks for now; link.json is the leader's alone
                p = self.peers.get(name)
                if not p: return
                if code in (0, 401, 403) or mh.startswith('on'): p.cap = {}
                else: p.cap[fam] = min(p.cap.get(fam, 0), max(0, llmshare.Counted(name, fam).held() - 1))
            llmshare.nudge('peer-poller'); return
        with self.lock:
            p = self.peers.get(name)
            if not p: return
            was = p.state
            if code in (401, 403): p.state, p.why, p.refused_token, p.refused_at, p.cap = 'refused', f'auth failed (HTTP {code}): peer-token mismatch', token(), time.time(), {}
            elif mh.startswith('on'):
                p.state, p.why, p.cap = 'maintenance', 'maintenance window active' + (f" ({mh.split('why=', 1)[1]})" if 'why=' in mh else ''), {}
                p.next_at = time.time() + POLL
            elif code == 0: self._down(p, words)
            else:                                        # it could not take it now: nothing more until the next look
                p.cap[fam] = min(p.cap.get(fam, 0), max(0, llmshare.Counted(name, fam).held() - 1))
                p.next_at = 0.0
                if not (code in (429, 503) and hd.get('x-hub-admission') == 'capacity'):
                    p.strikes = [t for t in p.strikes if t > time.time() - STRIKE_WINDOW] + [time.time()]
                    if len(p.strikes) >= STRIKES:
                        p.strikes = []; self._down(p, f'{STRIKES} request failures within {STRIKE_WINDOW} s ({words or code})')
        self._changed(p, was)
        self.write(); WAKE.set()

    def _changed(self, p, was):
        """A peer whose state changed since `was`: the time it did, and one line in link-events.jsonl (names, states,
        the reason and the time; never anything a request carried)."""
        if p.state == was: return
        p.since = time.time()
        llmshare._append(EVENTS, dict(at=round(p.since, 1), peer=p.name, was=was, state=p.state, why=p.why), roll_at=1_000_000)

    def answered(self, c):
        """A request on a peer was answered: its failures in a row start again."""
        _, name = split(c)
        with self.lock:
            p = self.peers.get(name)
            if p: p.strikes = []

    # ---- the screens
    def view(self):
        out = []
        with self.lock:
            for name in self.order:
                p = self.peers.get(name)
                if not p: continue
                fams = {}
                for b, f in ((p.report or {}).get('families') or {}).items() if p.state in ('up', 'maintenance') else ():
                    good, why = p.match.get(b, (False, None))
                    cap, here = p.cap.get(b, 0), self.held(name, b)
                    kind = f.get('kind') or ('embedding' if llmshare.embedding(b) else 'llm')
                    fams[b] = dict(kind=kind, match=good, why=why, slots=f.get('slots'), busy=f.get('busy'), cap=cap, here=here, first=p.first.get(b, 0),
                                   free_here=max(0, cap - here), copies=f.get('copies') or [], holders=f.get('holders') or {},
                                   answering=f.get('answering') or {}, fingerprint=f.get('fingerprint'),
                                   ctx=list(p.ctx[b]) if b in p.ctx else None)
                rep = p.report or {}
                d = dict(name=name, url=p.url, host=p.host, state=p.state, why=p.why, seen=round(p.seen_at, 1) if p.seen_at else None,
                         rtt_ms=round(p.rtt * 1000, 1) if p.rtt is not None else None, route=dict(interface=p.route[0], port=p.route[1]),
                         route_words=route_words(p.route[0], {p.route[0]: p.route[1]} if p.route[1] else {}) if p.route[0] else None,
                         address_words=address_words(p.host), next_at=round(p.next_at, 1), fails=p.fails, since=round(p.since, 1), families=fams,
                         maintenance=rep.get('maintenance'), switching=rep.get('switching') if p.state in ('up', 'maintenance') else None, off=bool((rep.get('maintenance') or {}).get('off')) if p.state == 'maintenance' else False,
                          keeper=rep.get('keeper'), version=rep.get('version'), batch_inference=rep.get('batch_inference'), batch_context=rep.get('batch_context'), their_name=rep.get('name'),
                           conversation_host=rep.get('conversation_host'), embedding_note=p.embedding_note,
                         memory=rep.get('memory') if p.state in ('up', 'maintenance') else None,
                         cpu=rep.get('cpu') if p.state in ('up', 'maintenance') and isinstance(rep.get('cpu'), dict) else None,
                         soc=rep.get('soc') if p.state in ('up', 'maintenance') else None,
                         claims=rep.get('claims') if p.state in ('up', 'maintenance') and isinstance(rep.get('claims'), list) else None)
                d['words'] = words(d)
                out.append(d)
        return out

    def write(self):
        """link.json, the leader's look for every screen and every follower (a follower never writes it)."""
        if not self.leader: return
        try:
            os.makedirs(os.path.dirname(STATE), exist_ok=True)
            llmshare._write(STATE, dict(at=round(time.time(), 1), me=me(), peers=self.view(), mine=self.mine,
                                        by=dict(pid=os.getpid(), gen=os.environ.get('LOCALMODELS_GEN'))))
            self.wrote = time.time()
        except OSError as e: errors.record('peer link: write link.json', e)


LINK = Link()


def switch(name, on, force=False, why=''):
    """Switch a peer's local models off or on from this gateway: POST /hub/off or /hub/on over the link, with the token.
    The peer does what `localmodels off` / `on` does there (its own leases refuse an off with 409 unless forced); this
    gateway then sees it in maintenance and routes nothing there until it is on. -> (HTTP code, body)."""
    c = configured().get(name)
    if not c: return 404, dict(ok=False, error=f"no peer named {name} in this host's settings (localmodels peer)")
    tok = token()
    if not tok: return 409, dict(ok=False, error=token_problem() or 'no peer-token on this host')
    body = b'{}' if on else json.dumps(dict(force=bool(force), why=llmshare.clean(why, 100) or '')).encode()
    try: code, data = fetch(c['url'], '/hub/on' if on else '/hub/off', {'X-Hub-Token': tok, 'X-Hub-From': me()}, timeout=15, method='POST', body=body)
    except OSError as e: return 502, dict(ok=False, error=f'peer {name}: {reach_words(e)}')
    except http.client.HTTPException as e: return 502, dict(ok=False, error=f'peer {name}: invalid response ({type(e).__name__}: {e})')
    try: j = json.loads(data or b'{}')
    except ValueError: j = {}
    if not isinstance(j, dict): j = {}
    if code in (401, 403) and not j.get('error'): j['error'] = f'auth failed (HTTP {code}): peer-token mismatch'
    if code == 403 and 'only inference' in str(j.get('error')): j['error'] = f'peer {name} runs a release without remote switching ({j["error"]}): install the current release there'
    return code, dict(j, peer=name)


def poller(stop=None):
    """The peer-poller role's loop, in one gateway on this Mac: it alone looks at the peers and writes link.json. Every
    second it looks at those that are due (each every 2 s while up); at once after a request to one failed here (WAKE);
    at all of them when another gateway touched run/nudge-peer-poller, and when it takes the role. stop: it returns
    between two looks, a follower again."""
    LINK.leader, seen, force = True, llmshare.nudged('peer-poller'), True
    while stop is None or not stop.is_set():
        try:
            if LINK.peers or configured(): LINK.poll(force=force)
        except Exception as e: errors.record('peer poller', e)
        if WAKE.wait(1.0): WAKE.clear()
        n = llmshare.nudged('peer-poller')
        force, seen = n > seen, max(n, seen)
    LINK.leader = False


# ---------------------------------------------------------------- every screen reads the front's look from link.json
def link_events(hours=24):
    """The changes of the peers' states in the last hours, oldest first: [{at, peer, was, state, why}]."""
    since, out = time.time() - hours * 3600, []
    for path in (EVENTS + '.1', EVENTS):
        try:
            for line in open(path):
                try: e = json.loads(line)
                except ValueError: continue
                if isinstance(e, dict) and e.get('at', 0) >= since: out.append(e)
        except OSError: pass
    return sorted(out, key=lambda e: e.get('at', 0))


def view(max_age=30):
    """The front's look at its peers, as the door last wrote it: [peer dicts], or [] when there are none (or the door has
    not looked for max_age seconds: its look is then stale, and each peer says so)."""
    try: d = json.load(open(STATE))
    except (OSError, ValueError): return []
    names = set(configured())
    out = [p for p in d.get('peers') or [] if p.get('name') in names]
    for p in out:
        if time.time() - float(d.get('at') or 0) > max_age: p.update(state='unknown', words=f"peer {p['name']}: state unknown (gateway has not polled for over {max_age} s; is it running?)")
        else: p['words'] = words(p)                      # said now ("looks again in 12 s" counts from now)
    return out


def ask_poll(wait=3):
    """Another gateway holds the peer-poller role: ask it to look now, and wait up to `wait` seconds for its newer link.json."""
    try: before = os.path.getmtime(STATE)
    except OSError: before = 0.0
    llmshare.nudge('peer-poller')
    end = time.time() + wait
    while time.time() < end:
        try:
            if os.path.getmtime(STATE) > before: return True
        except OSError: pass
        time.sleep(0.1)
    return False


def listen_words():
    """What the link listener does now, in words: this process's own when it holds the link-listener role, else what the
    holder wrote in run/link-listener.json."""
    if LISTEN.get('words') is not None: return LISTEN['words']
    try: return (json.load(open(os.path.join(llmshare.RUN, 'link-listener.json'))) or {}).get('words')
    except (OSError, ValueError, AttributeError): return None


def capacity(model):
    """How many requests at once this Mac's peers take for a family now (llmshare.at_once adds it): the peers up with
    the family matched, each with the slots it has free for this Mac."""
    fam = llmshare.family(model)
    return sum(int((p.get('families') or {}).get(fam, {}).get('cap') or 0) for p in view()
               if p.get('state') == 'up' and (p.get('families') or {}).get(fam, {}).get('match'))


def embedding_catalog(catalog):
    """The peers-only v0 catalog. A busy matching peer still serves its model once a slot opens."""
    families = llmshare.settings().get('families') or {}
    serving = {}
    for p in view():
        if p.get('state') != 'up': continue
        for b, f in (p.get('families') or {}).items():
            if b not in families or not f.get('match') or not f.get('slots'): continue
            embedding = llmshare.embedding(b, families)
            if f.get('kind') and (f['kind'] == 'embedding') != embedding: continue
            copies = [c for c in f.get('copies') or [] if usable_copy(c)]
            if not copies or any(c.get('fingerprint') and c['fingerprint'] != f.get('fingerprint') for c in copies): continue
            serving.setdefault(b, []).extend(c.get('context') for c in copies)
    rows = catalog.setdefault('data', [])
    by_id = {m.get('id'): m for m in rows if isinstance(m, dict) and m.get('type') in ('embeddings', 'llm', 'vlm')}
    for m in by_id.values():
        m['state'] = 'not-loaded'
        m.pop('loaded_context_length', None)
    for b, contexts in serving.items():
        m = by_id.get(b)
        if m is None:
            m = dict(id=b, object='model', type='embeddings' if llmshare.embedding(b, families) else 'llm'); rows.append(m)
        if (m['type'] == 'embeddings') != llmshare.embedding(b, families): continue
        m['state'] = 'loaded'
        if all(type(n) is int and n > 0 for n in contexts): m['loaded_context_length'] = min(contexts)
    return catalog


def words(p):
    """One peer in a line: state, link, and each family it serves as a replica for this gateway."""
    name, st = p.get('name'), p.get('state')
    if st == 'new': return f'peer {name}: not polled yet'
    if st == 'refused': return f"peer {name}: {p.get('why')}"
    if st == 'down':
        left = max(0, int((p.get('next_at') or 0) - time.time()))
        return f"peer {name}: unreachable ({p.get('why')}); next poll in {left} s (backoff)"
    if st == 'unknown': return p.get('words') or f'peer {name}: state unknown'
    if st == 'maintenance': return f"peer {name}: {p.get('why') or 'maintenance window active'}; excluded from routing"
    route = p.get('route') or {}
    link = (f", {p['rtt_ms']:.1f} ms RTT" if p.get('rtt_ms') is not None else '') + \
           (f" via {route.get('port') or route.get('interface')}" + (f" ({route['interface']})" if route.get('port') and route['interface'] not in route['port'] else '')
            if route.get('interface') and route['interface'] != 'lo0' else '')
    bits = []
    for b, f in (p.get('families') or {}).items():
        if not f.get('match'): bits.append(f"{b} excluded: {f.get('why')}"); continue
        n = len(f.get('copies') or [])
        bits.append(f"{b}: {n} instance{'s' if n != 1 else ''}, {f.get('free_here')}/{f.get('slots')} slots free for this gateway ({f.get('busy')} busy, {f.get('here')} from this gateway)")
    warn = [w for w in (p.get('route_words'), p.get('address_words'), p.get('embedding_note')) if w] + list((p.get('keeper') or {}).get('warnings') or [])
    if p.get('version') and p['version'] != VERSION: warn.append(f"runs release {p['version']}, this host {VERSION}")
    cpu = p.get('cpu') or {}
    if cpu.get('saturated') and isinstance(cpu.get('busy'), (int, float)): warn.append(f"its CPU saturated ({100 * cpu['busy']:.0f}% busy): not put first when this host's CPU is")
    return f"peer {name}: reachable{link} · " + ('; '.join(bits) or 'no model loaded') + (' · ' + '; '.join(warn) if warn else '')
