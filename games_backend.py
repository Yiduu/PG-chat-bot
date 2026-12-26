"""
games_backend.py - server-side scoring + weekly leaderboard for Christian Vent Games.

Wire-up (in bot.py, after flask_app and the helper functions are defined, e.g. next to the
existing /api/mini-app/games/access route, and after init_db()):

    import games_backend
    games_backend.register(flask_app, db_execute, db_fetch_one, db_fetch_all,
                           _verified_user, get_user_cached)

Env:  GAMES_PUBLIC=1   -> everyone can play (default: admin-only preview, as today)

Design rules
  * The player is ALWAYS taken from Telegram's signed initData (_verified_user). The client never
    sends a user id or a name.
  * The vent name shown on boards is read from `users` at request time (anonymous_name +
    avatar_emoji), so renames show up immediately.
  * Questions are served without answers. Each round is checked by the server (/check), hints come
    from the server (/hint), and /submit only totals what the server itself recorded.
  * Memory cards are dealt face down and stay on the server: each flip is a request (/flip), and the
    server counts the moves.
  * Players get questions they have not seen first, then the ones seen longest ago.
  * Gems, hearts, the daily gift and the 7-day streak stay client-side conveniences. They never
    touch leaderboard points.
"""
import hashlib
import json
from datetime import datetime, timezone
import os
import random
import re
import uuid

from flask import jsonify, request

# ------------------------------------------------------------------ question bank (server-side)
NAMES = [
    {'a': ['ዘ', 'ኬ', 'ዎ', 'ስ'], 'clue': 'ኢየሱስን ለማየት በሾላ ዛፍ ላይ የወጣ ቀራጭ።', 'book': 'ሉቃስ'},
    {'a': ['አ', 'ብ', 'ር', 'ሃ', 'ም'], 'clue': 'የብዙ ሕዝብ አባት፣ የእግዚአብሔር ወዳጅ ተብሎ የተጠራ።', 'book': 'ዘፍጥረት'},
    {'a': ['ዮ', 'ሴ', 'ፍ'], 'clue': 'በወንድሞቹ ተሸጦ በግብፅ ላይ ገዥ የሆነ።', 'book': 'ዘፍጥረት'},
    {'a': ['ኤ', 'ል', 'ያ', 'ስ'], 'clue': 'በእሳት ሰረገላ ወደ ሰማይ የተወሰደ ነቢይ።', 'book': '2 ነገሥት'},
    {'a': ['ሳ', 'ሙ', 'ኤ', 'ል'], 'clue': 'በልጅነቱ በሌሊት እግዚአብሔር በስሙ የጠራው።', 'book': '1 ሳሙኤል'},
    {'a': ['ጴ', 'ጥ', 'ሮ', 'ስ'], 'clue': 'በውኃ ላይ ወደ ኢየሱስ የተራመደ ደቀ መዝሙር።', 'book': 'ማቴዎስ'},
]
VERSES = [
    {'ref': 'መዝሙር 23፥1', 'w': ['እግዚአብሔር', 'እረኛዬ', 'ነው፤', 'የሚያሳጣኝም', 'የለም።']},
    {'ref': 'ዕብራውያን 13፥8', 'w': ['ኢየሱስ', 'ክርስቶስ', 'ትናንትና', 'ዛሬ', 'እስከ', 'ለዘላለም', 'ያው', 'ነው።']},
    {'ref': 'ፊልጵስዩስ 4፥13', 'w': ['ኃይልን', 'በሚሰጠኝ', 'በክርስቶስ', 'ሁሉን', 'እችላለሁ።']},
]
PAIRS = [['ዳንኤል', 'የአንበሶች ጉድጓድ'], ['ኖኅ', 'መርከብ ሠራ'], ['ዮናስ', 'በዓሣ ሆድ ሦስት ቀን'],
         ['ዳዊት', 'ጎልያድን ድል ነሣ'], ['አስቴር', 'ሕዝቧን አዳነች'], ['ሙሴ', 'ባሕሩን ከፈለ']]
MEMORY_PAIRS = 6          # pairs per memory game
NAME_ROUNDS, VERSE_ROUNDS = 5, 3   # questions per game, picked at random from the bank
KINDS = ('name', 'verse', 'pair')
GAME_KIND = {'scramble': 'name', 'verse': 'verse', 'memory': 'pair'}
GAME_ROUNDS = {'scramble': NAME_ROUNDS, 'verse': VERSE_ROUNDS, 'memory': MEMORY_PAIRS}
LEVELS = ('easy', 'medium', 'hard')
LEVEL_WORDS = {'easy': 'easy', 'ቀላል': 'easy', 'medium': 'medium', 'መካከለኛ': 'medium', 'hard': 'hard', 'ከባድ': 'hard'}
LEVEL_MULT = {'easy': 1.0, 'medium': 1.5, 'hard': 2.0}      # points multiplier
LEVEL_PAIRS = {'easy': 4, 'medium': 6, 'hard': 8}           # memory cards: pairs per level
NEXT_LEVELS = {'easy': ('medium', 'hard'), 'medium': ('easy', 'hard'), 'hard': ('medium', 'easy')}



# ---------------------------------------------------------------- wordings the admin can change
# Every Amharic phrase in static/games.html is found automatically; the admin page lists them and stores
# replacements in game_texts. The page is served with the replacements applied (see render_page).
GE = 'ሀ-፿'
_PHRASE = re.compile(f'[{GE}](?:[{GE}0-9 ፣።፤፥፦!?,.:·…\\-+%×✓]*[{GE}])?')
SECTION_LABELS = {'hub': 'Home', 'profile': 'Profile', 'board': 'Leaderboard', 'event': 'Competition page',
                  'scramble': 'Game · names', 'verse': 'Game · verses', 'memory': 'Game · memory', 'results': 'Results'}

# Messages sent from the server (channel post, winner DM, errors). {name} placeholders are filled in.
TEXT_DEFAULTS = {
    'msg:channel_head': ('Channel post · title', '🏆 <b>{title}</b> — አሸናፊዎች!', ['title']),
    'msg:channel_winner': ('Channel post · one winner line', '{medal} {avatar} {name} — {points} ነጥብ', ['medal', 'avatar', 'name', 'points', 'place']),
    'msg:channel_prize': ('Channel post · prize line (only if a prize was set)', '🎁 ሽልማት: {prize}', ['prize']),
    'msg:channel_foot': ('Channel post · last line', 'ለተሳተፋችሁ ሁሉ እናመሰግናለን! 🙏', []),
    'msg:dm': ('Private message to each winner', '🎉 እንኳን ደስ አለዎት! በ<b>{title}</b> {medal} {place}ኛ ወጥተዋል ({points} ነጥብ)።\n\n🎁 {prize}\nአስተዳዳሪው ሽልማቱን ለመስጠት በዚህ ቦት በኩል ያገኝዎታል።',
               ['title', 'medal', 'place', 'points', 'prize']),
    'msg:not_open': ('Shown when a competition game is opened too late', 'ውድድሩ አሁን ክፍት አይደለም', []),
    'msg:played': ('Shown when someone tries a competition game a second time', 'ይህን ጨዋታ በዚህ ውድድር ተጫውተዋል። አንድ ጊዜ ብቻ ነው።', []),
}
_TAGS = re.compile(r'</?(?:b|i|u|code)>')


def _letters(p):
    return sum(1 for ch in p if 'ሀ' <= ch <= '፟')


def extract_phrases(html):
    """Unique Amharic phrases in first-seen order: [{phrase, count, ctx, group}]."""
    script_at = html.find('<script>')
    found = {}
    for m in _PHRASE.finditer(html):
        ph = m.group(0)
        if _letters(ph) < 2:
            continue
        if ph in found:
            found[ph]['count'] += 1
            continue
        ls = html.rfind('\n', 0, m.start()) + 1
        le = html.find('\n', m.end())
        line = html[ls:le if le != -1 else len(html)]
        at = m.start() - ls
        lo = max(0, at - 45)
        ctx = re.sub(r'\s+', ' ', line[lo:at + len(ph) + 45]).strip()
        if m.start() < script_at or script_at == -1:
            ids = re.findall(r'id="s-(\w+)"', html[:m.start()])
            group = SECTION_LABELS.get(ids[-1], 'Other') if ids else 'Other'
        elif 'toast(' in line:
            group = 'Pop-up messages'
        elif 'say(' in line:
            group = "Lamb's speech"
        elif 'sheet(' in line:
            group = 'Dialogs'
        else:
            group = 'In-game text'
        found[ph] = {'phrase': ph, 'count': 1, 'ctx': ctx, 'group': group}
    return list(found.values())


_alt_cache = {}


def apply_phrases(text, phrases, overrides):
    """Replace whole phrases (never inside a longer Amharic word) in a single pass, so replacements never cascade."""
    if not overrides:
        return text
    key = tuple(sorted(phrases, key=len, reverse=True))
    rx = _alt_cache.get(key)
    if rx is None:
        rx = re.compile(f'(?<![{GE}])(?:' + '|'.join(re.escape(x) for x in key) + f')(?![{GE}])')
        if len(_alt_cache) > 8:
            _alt_cache.clear()
        _alt_cache[key] = rx
    return rx.sub(lambda m: overrides.get(m.group(0), m.group(0)), text)


def clean_replacement(t, allow_tags=False, multiline=False):
    """Make admin-typed text safe to drop into HTML and JavaScript. Returns (text, error)."""
    t = str(t or '').replace('\r', '')
    if not multiline:
        t = ' '.join(t.split())
    else:
        t = '\n'.join(x.rstrip() for x in t.strip().split('\n'))
    t = t.replace("'", '’').replace('"', '”')           # straight quotes would break the page
    if len(t) > (600 if multiline else 300):
        return None, 'Too long'
    if any(c in t for c in '`\\{}$') and not allow_tags:
        return None, 'Please do not use these characters: ` \\ $ { }'
    if not allow_tags and any(c in t for c in '<>&'):
        return None, 'Please do not use < > &'
    return t, None


def check_template(key, text):
    """Validate a server message template: only its own {placeholders}, and only simple Telegram tags."""
    label, default, names = TEXT_DEFAULTS[key]
    t, err = clean_replacement(text, allow_tags=True, multiline=True)
    if err:
        return None, err
    for ph in re.findall(r'\{(\w*)\}', t):
        if ph not in names:
            return None, 'Unknown {' + ph + '}. You can use: ' + (', '.join('{' + n + '}' for n in names) or 'none')
    if re.sub(r'\{\w*\}', '', t).count('{') or t.count('}') != len(re.findall(r'\{\w*\}', t)):
        return None, 'Curly brackets must be a placeholder like {title}'
    rest = _TAGS.sub('', t)
    if '<' in rest or '>' in rest or '&' in rest:
        return None, 'Only <b> <i> <u> <code> tags are allowed, and please do not use &'
    return t, None


def rounds(game, level):
    return LEVEL_PAIRS[level] if game == 'memory' else GAME_ROUNDS[game]
NOW_UTC = "(NOW() AT TIME ZONE 'UTC')"
PRIZE_PLACES = 3

GAMES = ('scramble', 'memory', 'verse')
PTS_SCRAMBLE, PTS_SCRAMBLE_HINT = 20, 15
PTS_VERSE, PTS_VERSE_HINT = 40, 25     # 25 when the verse needed a retry or a hint
MEMORY_MAX, MEMORY_MIN = 60, 20
MIN_SECS_PER_ROUND = 1            # faster than this is a bot
SESSION_TTL_MIN = 30
DAILY_PLAY_CAP = 30               # finished games per user per day that can earn points
MAX_TRIES = 60                    # wrong guesses per question before the server stops answering

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS game_profiles (
        user_id TEXT PRIMARY KEY REFERENCES users(user_id),
        total_points INTEGER DEFAULT 0,
        gems INTEGER DEFAULT 50,
        games_played INTEGER DEFAULT 0,
        streak_days INTEGER DEFAULT 0,
        last_streak_date DATE,
        last_gift_date DATE
    )""",
    """CREATE TABLE IF NOT EXISTS game_sessions (
        session_id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        game TEXT NOT NULL,
        payload TEXT NOT NULL,
        started_at TIMESTAMP DEFAULT LOCALTIMESTAMP,
        finished BOOLEAN DEFAULT FALSE
    )""",
    """CREATE TABLE IF NOT EXISTS game_scores (
        id SERIAL PRIMARY KEY,
        user_id TEXT NOT NULL REFERENCES users(user_id),
        game TEXT NOT NULL,
        points INTEGER NOT NULL,
        correct INTEGER, total INTEGER, secs INTEGER,
        week_start DATE NOT NULL,
        played_at TIMESTAMP DEFAULT LOCALTIMESTAMP
    )""",
    "CREATE INDEX IF NOT EXISTS idx_game_scores_week ON game_scores (week_start, user_id)",
    """CREATE TABLE IF NOT EXISTS game_questions (
        id SERIAL PRIMARY KEY,
        kind TEXT NOT NULL,
        answer TEXT NOT NULL,
        clue TEXT NOT NULL DEFAULT '',
        book TEXT NOT NULL DEFAULT '',
        active BOOLEAN NOT NULL DEFAULT TRUE,
        created_at TIMESTAMP DEFAULT LOCALTIMESTAMP
    )""",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_game_questions ON game_questions (kind, answer)",
    """CREATE TABLE IF NOT EXISTS game_events (
        id SERIAL PRIMARY KEY,
        title TEXT NOT NULL,
        prize TEXT NOT NULL DEFAULT '',
        starts_at TIMESTAMP NOT NULL,          -- UTC
        ends_at TIMESTAMP NOT NULL,            -- UTC
        games TEXT NOT NULL,                   -- JSON list, e.g. ["scramble","verse"]
        questions TEXT NOT NULL,               -- JSON {game: [question ids]}: the same set for everyone
        excluded TEXT NOT NULL DEFAULT '[]',   -- JSON list of user ids the admin ruled out of the prizes
        announced_at TIMESTAMP,
        created_at TIMESTAMP DEFAULT (NOW() AT TIME ZONE 'UTC')
    )""",
    "ALTER TABLE game_scores ADD COLUMN IF NOT EXISTS event_id INTEGER",
    "CREATE INDEX IF NOT EXISTS idx_game_scores_event ON game_scores (event_id, user_id)",
    "CREATE INDEX IF NOT EXISTS idx_game_sessions_user ON game_sessions (user_id, started_at)",
    "ALTER TABLE game_sessions ADD COLUMN IF NOT EXISTS event_id INTEGER",
    # one attempt per game per competition, enforced by the database itself
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_game_sessions_event ON game_sessions (user_id, game, event_id) "
    "WHERE event_id IS NOT NULL",
    "ALTER TABLE game_questions ADD COLUMN IF NOT EXISTS level TEXT",
    "CREATE TABLE IF NOT EXISTS game_texts (phrase TEXT PRIMARY KEY, replacement TEXT NOT NULL)",
    "ALTER TABLE game_events ADD COLUMN IF NOT EXISTS level TEXT NOT NULL DEFAULT 'medium'",
    """CREATE TABLE IF NOT EXISTS game_seen (
        user_id TEXT NOT NULL,
        question_id INTEGER NOT NULL,
        seen_at TIMESTAMP NOT NULL DEFAULT LOCALTIMESTAMP,
        PRIMARY KEY (user_id, question_id)
    )""",
    "ALTER TABLE game_sessions ADD COLUMN IF NOT EXISTS daily_date DATE",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_game_sessions_daily ON game_sessions (user_id, daily_date) "
    "WHERE daily_date IS NOT NULL",
]

WEEK_START_SQL = "date_trunc('week', LOCALTIMESTAMP)::date"
DAILY_MULT = 2.0            # the once-a-day challenge is worth double
SPEED_BONUS_MAX = 0.5       # up to +50% for a fast finish
SURF_POINTS = {'easy': 40, 'medium': 60, 'hard': 80}
SURF_NO_HIT, SURF_COIN_MAX = 10, 10
SPEED_PAR = {'scramble': 30, 'verse': 60, 'memory': 10, 'surf': 15}   # seconds per name, verse or pair; slower earns no bonus


# ------------------------------------------------------------------ pure helpers (unit-testable)
def public_name(user_id, row):
    """The vent name for boards: avatar + anonymous_name. Players still called plain 'Anonymous'
    get a stable 4-char tag so a board isn't ten identical rows (the tag is a hash, not the id)."""
    name = ((row or {}).get('anonymous_name') or 'Anonymous').strip() or 'Anonymous'
    if name.lower() == 'anonymous':
        tag = hashlib.sha256((os.getenv('SECRET_KEY', '') + str(user_id)).encode()).hexdigest()[:4]
        name = f'Anonymous #{tag}'
    return name


def round_points(game, assisted):
    if game == 'scramble':
        return PTS_SCRAMBLE_HINT if assisted else PTS_SCRAMBLE
    return PTS_VERSE_HINT if assisted else PTS_VERSE


def name_letters(name):
    """Ethiopic letters are one character each, so a name splits into its letters directly."""
    return [c for c in str(name) if not c.isspace()]


def verse_words(text):
    return str(text).split()


KIND_WORDS = {'name': 'name', 'ስም': 'name', 'verse': 'verse', 'ጥቅስ': 'verse', 'pair': 'pair', 'ጥንድ': 'pair'}


def auto_level(kind, answer, clue=''):
    """A fair first guess when nobody chose a level: longer names / verses are harder."""
    if kind == 'name':
        n = len(name_letters(answer)); return 'easy' if n <= 4 else 'medium' if n <= 6 else 'hard'
    if kind == 'verse':
        n = len(verse_words(answer)); return 'easy' if n <= 7 else 'medium' if n <= 11 else 'hard'
    n = len(str(clue)); return 'easy' if n <= 12 else 'medium' if n <= 20 else 'hard'


def validate_item(kind, answer, clue, book):
    """Returns a short reason when the question is not usable, else None."""
    if kind == 'name':
        if not 2 <= len(name_letters(answer)) <= 10:
            return 'Name must be 2 to 10 letters'
        if answer in clue:
            return 'The clue gives the name away'
    elif kind == 'verse':
        w = verse_words(answer)
        if not 3 <= len(w) <= 16 or any(len(x) > 38 for x in w):
            return 'Verse must be 3 to 16 words'
    else:
        if not answer or not clue or len(answer) > 20 or len(clue) > 30:
            return 'Keep the name under 20 and the story under 30 characters'
    if not clue or len(clue) > 200:
        return 'Clue/reference is empty or too long'
    return None


def parse_bulk(text):
    """Parse pasted lines like
         NAME  | easy | ዘኬዎስ | ኢየሱስን ለማየት በሾላ ዛፍ ላይ የወጣ ቀራጭ። | ሉቃስ
         VERSE | medium | መዝሙር 23፥1 | እግዚአብሔር እረኛዬ ነው፤ የሚያሳጣኝም የለም።
         PAIR  | hard | ዳንኤል | የአንበሶች ጉድጓድ
    The level (easy | medium | hard, or ቀላል | መካከለኛ | ከባድ) is optional: without it a level is guessed.
    Blank lines, '#' comments, list bullets/numbers and ``` fences are ignored.
    Returns (items, errors): items are dicts {kind, level, answer, clue, book}; errors are (line_no, text, reason)."""
    items, errors, seen = [], [], set()
    for n, raw in enumerate(str(text or '').splitlines(), 1):
        line = raw.strip().strip('`').strip()
        line = line.lstrip('-*•').strip()
        while line and (line[0].isdigit() or line[0] in '.)'):
            line = line[1:]
        line = line.strip()
        if not line or line.startswith('#') or '|' not in line:
            continue   # blank, comment, or the AI's own chatter
        parts = [x.strip() for x in line.strip('|').split('|')]
        kind = KIND_WORDS.get(parts[0].lower())
        if not kind:
            errors.append((n, raw.strip(), 'Start the line with NAME, VERSE or PAIR'))
            continue
        level = None
        if len(parts) > 1 and parts[1].lower() in LEVEL_WORDS:
            level = LEVEL_WORDS[parts[1].lower()]
            parts = parts[:1] + parts[2:]
        if len(parts) < 3:
            errors.append((n, raw.strip(), {'name': 'NAME needs: NAME | level | name | clue | book',
                                            'verse': 'VERSE needs: VERSE | level | reference | verse text',
                                            'pair': 'PAIR needs: PAIR | level | name | short story'}[kind])); continue
        if kind == 'name':
            answer, clue, book = parts[1], parts[2], (parts[3] if len(parts) > 3 else '')
        elif kind == 'verse':
            book, clue, answer = '', parts[1], ' '.join(verse_words(parts[2]))
        else:
            answer, clue, book = parts[1], parts[2], ''
        bad_reason = validate_item(kind, answer, clue, book)
        if bad_reason:
            errors.append((n, raw.strip(), bad_reason)); continue
        if (kind, answer) in seen:
            errors.append((n, raw.strip(), 'Repeated in this paste')); continue
        seen.add((kind, answer))
        items.append({'kind': kind, 'level': level or auto_level(kind, answer, clue),
                      'answer': answer, 'clue': clue, 'book': book})
    return items, errors


def first_wrong_position(current, correct):
    """Index of the first slot that is empty or wrong (None when the whole answer is right)."""
    for i, c in enumerate(correct):
        if i >= len(current) or current[i] != c:
            return i
    return None


def score_memory(moves, pairs=MEMORY_PAIRS):
    """Perfect play is `pairs` moves. Every extra move costs 2 points, floor MEMORY_MIN."""
    if moves < pairs:
        return None                     # impossible
    return max(MEMORY_MIN, MEMORY_MAX - (moves - pairs) * 2)


def freshest_first(rows, seen):
    """Random order, but never-seen questions come first and then the ones seen longest ago.
    seen maps question id -> when this player last got it."""
    rows = list(rows)
    random.shuffle(rows)
    return sorted(rows, key=lambda r: (r['id'] in seen, seen.get(r['id']) or datetime.min))


def scramble(seq):
    """A shuffle that does not give the answer away: never the original order, and (from 4 pieces up)
    at most one piece left in its own place or still followed by its original neighbour."""
    seq = list(seq)
    n = len(seq)
    if len(set(seq)) < 2:
        return seq
    follows = set(zip(seq, seq[1:]))
    limit = 1 if n >= 4 else 2
    best, best_score = None, None
    for _ in range(200):
        out = random.sample(seq, n)
        if out == seq:
            continue
        score = sum(a == b for a, b in zip(out, seq))
        if n >= 3:
            score += sum(pair in follows for pair in zip(out, out[1:]))
        if score <= limit:
            return out
        if best is None or score < best_score:
            best, best_score = out, score
    return best or seq[::-1]


def speed_bonus(game, pts, solved, secs):
    """Up to SPEED_BONUS_MAX extra for finishing fast. It fades evenly to nothing at the par time.
    Par grows only with what was actually solved, so skipping does not buy a bonus."""
    par = SPEED_PAR[game] * solved
    if par <= 0 or secs >= par:
        return 0
    return int(round(pts * SPEED_BONUS_MAX * (1 - secs / par)))


def surf_points(level, words, ride, boss, hits, coins, won):
    """Lami Surf is played on the phone, so these numbers come from the player's device. They are clamped
    to what the verse allows, and the total can never pass the maximum for the level."""
    clamp = lambda v, hi: max(0, min(hi, v)) if type(v) is int else 0
    ride, boss = clamp(ride, words), clamp(boss, words)
    base = SURF_POINTS.get(level, SURF_POINTS['medium'])
    if won is True and ride == words and boss == words:
        return base + (SURF_NO_HIT if hits == 0 else 0) + clamp(coins, SURF_COIN_MAX)
    return int(base * (ride + boss) / (4 * words)) if words else 0      # a lost run is worth at most half


def build_deck(pairs):
    """Shuffled face-down cards: one name card and one story card per pair."""
    deck = [{'kind': 'P', 'pair': i, 'text': name} for i, (name, _) in enumerate(pairs)]
    deck += [{'kind': 'S', 'pair': i, 'text': story} for i, (_, story) in enumerate(pairs)]
    random.shuffle(deck)
    return deck


def cards_match(a, b, stories):
    """A name card and a story card whose text belongs to that name. Comparing the story text means
    two pairs with the same story can be matched either way round."""
    if a['kind'] == b['kind']:
        return False
    return stories[a['pair']] == stories[b['pair']]


def event_standings(rows, excluded=()):
    """rows: best run per (user, game) as dicts {user_id, points, secs}. Event score = sum of each
    player's best score per game (replaying the same fixed questions cannot farm points); ties go to
    the faster total time. Excluded players stay on the board but get no prize place."""
    tot = {}
    for r in rows:
        t = tot.setdefault(r['user_id'], [0, 0])
        t[0] += int(r['points']); t[1] += int(r['secs'] or 0)
    order = sorted(tot.items(), key=lambda kv: (-kv[1][0], kv[1][1], kv[0]))
    out, place = [], 0
    for rank, (uid, (pts, secs)) in enumerate(order, 1):
        ok = uid not in excluded
        if ok:
            place += 1
        out.append({'user_id': uid, 'rank': rank, 'points': pts, 'secs': secs,
                    'excluded': not ok, 'place': place if ok else None})
    return out


def _is_str_list(v):
    return isinstance(v, list) and len(v) < 40 and all(x is None or (isinstance(x, str) and len(x) < 40) for x in v)


# ------------------------------------------------------------------ routes
def register(app, db_execute, db_fetch_one, db_fetch_all, verified_user, get_user_cached,
             send_message=None, channel_id=None):
    import threading
    public = os.getenv('GAMES_PUBLIC', '').strip().lower() in ('1', 'true', 'yes', 'on')
    _ready = {'ok': False}
    _lock = threading.Lock()

    def ensure_schema():
        # lazy, so it does not matter whether init_db() has already created `users` at import time
        if _ready['ok']:
            return
        with _lock:
            if not _ready['ok']:
                for stmt in SCHEMA:
                    db_execute(stmt)
                if not db_fetch_one("SELECT 1 AS x FROM game_questions LIMIT 1"):
                    seed = ([('name', ''.join(q['a']), q['clue'], q['book']) for q in NAMES] +
                            [('verse', ' '.join(v['w']), v['ref'], '') for v in VERSES] +
                            [('pair', a, b, '') for a, b in PAIRS])
                    for row in seed:
                        db_execute("INSERT INTO game_questions (kind, answer, clue, book) VALUES (%s,%s,%s,%s) "
                                   "ON CONFLICT DO NOTHING", row)
                for r in db_fetch_all("SELECT id, kind, answer, clue FROM game_questions WHERE level IS NULL") or []:
                    db_execute("UPDATE game_questions SET level=%s WHERE id=%s",
                               (auto_level(r['kind'], r['answer'], r['clue']), r['id']))
                _ready['ok'] = True

    def bank(kind):
        return db_fetch_all("SELECT id, answer, clue, book, level FROM game_questions WHERE kind=%s AND active "
                            "ORDER BY id", (kind,)) or []

    def protected_ids():
        """Questions saved inside a running or upcoming competition. These are never deleted, only switched off."""
        ids = set()
        for e in db_fetch_all(f"SELECT questions FROM game_events WHERE ends_at > {NOW_UTC}") or []:
            for lst in json.loads(e['questions'] or '{}').values():
                ids.update(lst)
        return ids

    def seen_by(uid):
        rows = db_fetch_all("SELECT question_id, seen_at FROM game_seen WHERE user_id=%s", (uid,)) or []
        return {r['question_id']: r['seen_at'] for r in rows}

    def mark_seen(uid, ids):
        ids = [i for i in ids if i > 0]
        if ids:
            db_execute("INSERT INTO game_seen (user_id, question_id) SELECT %s, unnest(%s::int[]) "
                       "ON CONFLICT (user_id, question_id) DO UPDATE SET seen_at = LOCALTIMESTAMP", (uid, ids))

    def pick(kind, level, n, hold=(), seen=None):
        """n random questions of this level, unseen ones first; tops up from the nearest levels,
        and last of all from `hold`."""
        allrows, out = bank(kind), []
        for held in (False, True):
            for lv in (level,) + NEXT_LEVELS[level]:
                grp = [r for r in allrows if r['level'] == lv and ((r['id'] in hold) == held)]
                out += freshest_first(grp, seen or {})[:n - len(out)]
                if len(out) >= n:
                    break
            if len(out) >= n:
                break
        random.shuffle(out)     # otherwise the order would always go level by level
        return out

    def event_row(where, params=(), order='starts_at'):
        r = db_fetch_one(f"SELECT * FROM game_events WHERE {where} ORDER BY {order} LIMIT 1", params)
        if r:
            r = dict(r)
            r['games'] = json.loads(r['games']); r['questions'] = json.loads(r['questions'])
            r['excluded'] = json.loads(r['excluded'] or '[]')
        return r

    def played_in(event_id, uid, game=None):
        rows = db_fetch_all("SELECT DISTINCT game FROM game_sessions WHERE event_id=%s AND user_id=%s",
                            (event_id, uid)) or []
        games = [r['game'] for r in rows]
        return (game in games) if game else games

    def live_event():
        return event_row(f"starts_at <= {NOW_UTC} AND ends_at > {NOW_UTC}")

    def daily_row():
        """Today's name question, the same for everyone. Competition questions are never used."""
        prot = protected_ids()
        rows = [r for r in bank('name') if r['id'] not in prot]
        if not rows:
            return None
        # every question comes up once per cycle, in an order nobody can guess from the question list
        cycle, day = divmod(db_fetch_one("SELECT (CURRENT_DATE - DATE '2024-01-01') AS d")['d'], len(rows))
        random.Random(f"{os.getenv('SECRET_KEY', '')}:{cycle}").shuffle(rows)
        return rows[day]

    def rows_by_ids(ids):
        if not ids:
            return []
        rows = db_fetch_all("SELECT id, answer, clue, book FROM game_questions WHERE id = ANY(%s)", (list(ids),)) or []
        return [dict(r) for r in rows]

    def standings(ev):
        bank_abandoned(ev)
        rows = db_fetch_all("""SELECT DISTINCT ON (user_id, game) user_id, game, points, secs
                               FROM game_scores WHERE event_id=%s
                               ORDER BY user_id, game, points DESC, secs ASC""", (ev['id'],)) or []
        return event_standings([dict(r) for r in rows], set(ev['excluded']))

    def board_rows(ev, uid=None, limit=20):
        st = standings(ev)
        users = {}
        for r in st[:limit] + [x for x in st if x['user_id'] == uid]:
            if r['user_id'] not in users:
                users[r['user_id']] = get_user_cached(r['user_id']) or {}
        out = []
        for r in st:
            if r['rank'] > limit and r['user_id'] != uid:
                continue
            u = users.get(r['user_id'], {})
            out.append({'rank': r['rank'], 'place': r['place'], 'excluded': r['excluded'],
                        'name': public_name(r['user_id'], u), 'avatar': u.get('avatar_emoji') or '',
                        'points': r['points'], 'secs': r['secs'], 'me': r['user_id'] == uid,
                        'uid': r['user_id']})
        return out

    def event_public(ev):
        return {'id': ev['id'], 'title': ev['title'], 'prize': ev['prize'], 'games': ev['games'],
                'starts_at': ev['starts_at'].isoformat() + 'Z', 'ends_at': ev['ends_at'].isoformat() + 'Z',
                'announced': ev['announced_at'] is not None, 'level': ev['level']}

    def who():
        uid, err = verified_user(require_admin=not public)
        if not err:
            ensure_schema()
        return uid, err

    def load_session(sid, uid):
        row = db_fetch_one("""SELECT game, payload, finished, event_id,
                                     EXTRACT(EPOCH FROM (LOCALTIMESTAMP - started_at))::int AS elapsed
                              FROM game_sessions
                              WHERE session_id=%s AND user_id=%s
                                AND started_at > LOCALTIMESTAMP - make_interval(mins => %s)""",
                           (str(sid or ''), uid, SESSION_TTL_MIN))
        if not row or row['finished']:
            return None, None
        return row, json.loads(row['payload'])

    def save_payload(sid, p, old):
        """False when another request changed the session first (double taps, parallel calls)."""
        return bool(db_fetch_one("UPDATE game_sessions SET payload=%s WHERE session_id=%s AND payload=%s "
                                 "AND finished = FALSE RETURNING session_id", (json.dumps(p), sid, old)))

    def event_closed(event_id):
        return bool(event_id) and not db_fetch_one(
            f"SELECT 1 AS x FROM game_events WHERE id=%s AND ends_at > {NOW_UTC}", (event_id,))

    def record_score(uid, game, pts, correct, total, secs, event_id, started_at=None):
        profile_row(uid)
        if pts:
            week = "date_trunc('week', COALESCE(%s, LOCALTIMESTAMP))::date"
            db_execute(f"INSERT INTO game_scores (user_id, game, points, correct, total, secs, week_start, event_id) "
                       f"VALUES (%s,%s,%s,%s,%s,%s,{week},%s)",
                       (uid, game, pts, correct, total, secs, started_at, event_id))
        db_execute("UPDATE game_profiles SET total_points = total_points + %s, games_played = games_played + 1 "
                   "WHERE user_id=%s", (pts, uid))

    def bank_abandoned(ev):
        """A competition game that was quit half way still counts what the player had solved. Runs once the
        session can no longer be finished (its time ran out, or the competition is over)."""
        rows = db_fetch_all(f"""UPDATE game_sessions SET finished = TRUE
                WHERE event_id=%s AND finished = FALSE
                  AND (started_at <= LOCALTIMESTAMP - make_interval(mins => %s)
                       OR EXISTS (SELECT 1 FROM game_events WHERE id=%s AND ends_at <= {NOW_UTC}))
                RETURNING user_id, game, payload, started_at""", (ev['id'], SESSION_TTL_MIN, ev['id'])) or []
        for r in rows:
            p = json.loads(r['payload'])
            solved = p.get('solved') or {}
            if solved:
                pts = int(round(sum(solved.values()) * LEVEL_MULT.get(p.get('level'), 1.0)))
                record_score(r['user_id'], r['game'], pts, len(solved), len(p.get('picked', [])),
                             p.get('last', SESSION_TTL_MIN * 60), ev['id'], r['started_at'])

    def bad(msg, code=400):
        return jsonify({'success': False, 'error': msg}), code

    # ---- wordings
    def overrides():
        ensure_schema()
        return {r['phrase']: r['replacement'] for r in (db_fetch_all("SELECT phrase, replacement FROM game_texts") or [])}

    _cat = {'mtime': None, 'html': '', 'items': []}

    def page_catalog():
        path = os.path.join(app.static_folder, 'games.html')
        mt = os.path.getmtime(path)
        if _cat['mtime'] != mt:
            with open(path, encoding='utf-8') as f:
                _cat['html'] = f.read()
            _cat['items'] = extract_phrases(_cat['html'])
            _cat['mtime'] = mt
        return _cat['items']

    def render_page():
        """games.html with the admin's wordings applied. The file on disk is never changed."""
        from flask import Response
        try:
            items = page_catalog()
            ov = {k: v for k, v in overrides().items() if not k.startswith('msg:')}
            html = apply_phrases(_cat['html'], [i['phrase'] for i in items], ov)
        except Exception:
            with open(os.path.join(app.static_folder, 'games.html'), encoding='utf-8') as f:
                html = f.read()
        return Response(html, mimetype='text/html', headers={'Cache-Control': 'no-cache'})

    app.games_render_page = render_page

    def esc_html(t):
        return str(t).replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')

    def msg(key, ov=None, html=False, **vals):
        """A server message: the admin's version if set, else the default; {placeholders} filled in."""
        ov = overrides() if ov is None else ov
        text = ov.get(key) or TEXT_DEFAULTS[key][1]
        names = TEXT_DEFAULTS[key][2]
        return re.sub(r'\{(\w+)\}', lambda m: (esc_html(vals[m.group(1)]) if html and m.group(1) in ('title', 'prize', 'name', 'avatar')
                                                  else str(vals[m.group(1)])) if m.group(1) in names and m.group(1) in vals else m.group(0), text)

    def profile_row(uid):
        db_execute("INSERT INTO game_profiles (user_id) VALUES (%s) ON CONFLICT DO NOTHING", (uid,))

    @app.route('/api/mini-app/games/access', methods=['GET'], endpoint='games_access_v2')
    def games_access():
        uid, err = who()
        if err:
            return err
        can_edit = verified_user(require_admin=True)[1] is None
        return jsonify({'success': True, 'admin': not public, 'can_edit': can_edit})

    @app.route('/api/mini-app/games/profile', methods=['GET'])
    def games_profile():
        uid, err = who()
        if err:
            return err
        row = get_user_cached(uid) or {}
        profile_row(uid)
        p = dict(db_fetch_one("SELECT total_points, games_played FROM game_profiles WHERE user_id=%s", (uid,)))
        week = db_fetch_one(f"SELECT COALESCE(SUM(points),0) AS pts FROM game_scores "
                            f"WHERE user_id=%s AND week_start={WEEK_START_SQL}", (uid,))
        rank = db_fetch_one(f"""SELECT r FROM (
                SELECT user_id, ROW_NUMBER() OVER (ORDER BY SUM(points) DESC, user_id) AS r
                FROM game_scores WHERE week_start={WEEK_START_SQL} GROUP BY user_id) t
                WHERE user_id=%s""", (uid,))
        p.update(name=public_name(uid, row), avatar=row.get('avatar_emoji') or '',
                 week_points=int(week['pts']), week_rank=int(rank['r']) if rank else None)
        return jsonify({'success': True, 'data': p})

    def public_question(game, row):
        """One round as sent to the player (scrambled, without the answer) and its answer."""
        if game == 'scramble':
            ans = name_letters(row['answer'])
            return {'letters': scramble(ans), 'clue': row['clue'], 'book': row['book']}, ans
        ans = verse_words(row['answer'])
        return {'ref': row['clue'], 'words': scramble(ans)}, ans

    def start_daily(uid):
        """One scored try a day. Leaving before the end just resumes the same try later."""
        row = daily_row()
        if not row:
            return bad('No questions yet. Ask an admin to add some.', 503)
        old = db_fetch_one("SELECT session_id, payload, finished FROM game_sessions "
                           "WHERE user_id=%s AND daily_date=CURRENT_DATE", (uid,))
        if old and old['finished']:
            return bad("You've done today's challenge. Come back tomorrow!", 409)
        question, ans = public_question('scramble', row)
        if old:
            sid, p = old['session_id'], json.loads(old['payload'])
            question['letters'] = scramble(p['answers'][0])
            question.update(clue=p['clue'], book=p['book'])
            db_execute("UPDATE game_sessions SET started_at=LOCALTIMESTAMP WHERE session_id=%s", (sid,))
        else:
            sid = uuid.uuid4().hex
            p = {'picked': [row['id']], 'answers': [ans], 'solved': {}, 'hinted': [], 'tries': {},
                 'event_id': None, 'level': 'daily', 'clue': row['clue'], 'book': row['book']}
            db_execute("INSERT INTO game_sessions (session_id, user_id, game, payload, daily_date) "
                       "VALUES (%s,%s,'scramble',%s,CURRENT_DATE) ON CONFLICT DO NOTHING", (sid, uid, json.dumps(p)))
            mark_seen(uid, [row['id']])
        return jsonify({'success': True, 'session_id': sid, 'questions': [question], 'solved': list(p['solved']),
                        'event': None, 'level': 'daily', 'mult': DAILY_MULT})

    def start_surf(uid, level):
        """Lami Surf: one verse from the bank. Practice and weekly board only, never a competition."""
        rows = pick('verse', level, 1, protected_ids(), seen_by(uid))
        if not rows:
            return bad('No questions yet. Ask an admin to add some.', 503)
        row = rows[0]
        words = [w for w in verse_words(row['answer']) if any(c.isalnum() for c in w)]
        sid = uuid.uuid4().hex
        payload = {'picked': [row['id']], 'level': level, 'words': len(words),
                   'letters': sum(c.isalnum() for w in words for c in w)}
        db_execute("INSERT INTO game_sessions (session_id, user_id, game, payload) VALUES (%s,%s,'surf',%s)",
                   (sid, uid, json.dumps(payload)))
        mark_seen(uid, [row['id']])
        return jsonify({'success': True, 'session_id': sid, 'ref': row['clue'], 'words': words, 'level': level})

    @app.route('/api/mini-app/games/start', methods=['POST'])
    def games_start():
        uid, err = who()
        if err:
            return err
        req = request.get_json(silent=True) or {}
        if req.get('daily'):
            return start_daily(uid)
        game = req.get('game')
        if game not in GAMES and game != 'surf':
            return bad('Unknown game')
        n = db_fetch_one("SELECT COUNT(*) AS n FROM game_sessions WHERE user_id=%s "
                         "AND started_at > LOCALTIMESTAMP - interval '1 day'", (uid,))
        if int(n['n']) >= DAILY_PLAY_CAP * 3:
            return bad('Too many games today. Come back tomorrow!', 429)

        if game == 'surf':
            return start_surf(uid, req.get('level') if req.get('level') in LEVELS else 'medium')

        questions, picked, answers, pairs = [], [], [], []
        ev = None
        level = req.get('level') if req.get('level') in LEVELS else 'medium'
        if req.get('event'):
            ev = live_event()
            if not ev or game not in ev['games']:
                return bad(msg('msg:not_open'), 409)
            if played_in(ev['id'], uid, game):
                return bad(msg('msg:played'), 409)
        if ev:                                    # same questions for everyone, shuffled order
            level = ev['level']
            rows = rows_by_ids(ev['questions'].get(game, []))
            random.shuffle(rows)
        else:
            # practice games avoid questions saved for a current or upcoming competition
            rows = pick(GAME_KIND[game], level, rounds(game, level), protected_ids(), seen_by(uid))
        if game == 'memory':
            want = len(rows) if ev else rounds('memory', level)
            if len(rows) < want:                  # top up from the built-in pairs
                used = {r['answer'] for r in rows}
                rows = list(rows) + [{'id': -i, 'answer': a, 'clue': b} for i, (a, b) in enumerate(PAIRS, 1)
                                     if a not in used][:want - len(rows)]
            rows = rows[:want]
            picked = [r['id'] for r in rows]
            pairs = [[r['answer'], r['clue']] for r in rows]
        else:
            for r in rows:
                question, ans = public_question(game, r)
                picked.append(r['id']); answers.append(ans); questions.append(question)
        if not picked:
            return bad('No questions yet. Ask an admin to add some.', 503)

        sid = uuid.uuid4().hex
        payload = {'picked': picked, 'answers': answers, 'solved': {}, 'hinted': [], 'tries': {},
                   'event_id': ev['id'] if ev else None, 'level': level}
        cards = 0
        if game == 'memory':
            payload.update(deck=build_deck(pairs), stories=[b for _, b in pairs], matched=[], open=None, moves=0)
            cards = len(payload['deck'])
        try:
            db_execute("INSERT INTO game_sessions (session_id, user_id, game, payload, event_id) "
                       "VALUES (%s,%s,%s,%s,%s)", (sid, uid, game, json.dumps(payload), ev['id'] if ev else None))
        except Exception:
            if ev and played_in(ev['id'], uid, game):   # lost a double-tap race
                return bad(msg('msg:played'), 409)
            raise
        mark_seen(uid, picked)
        return jsonify({'success': True, 'session_id': sid, 'questions': questions, 'cards': cards,
                        'event': ev['title'] if ev else None, 'level': level, 'mult': LEVEL_MULT[level]})

    @app.route('/api/mini-app/games/flip', methods=['POST'])
    def games_flip():
        """Turns one memory card over. The second card of a turn counts as a move and is judged here."""
        uid, err = who()
        if err:
            return err
        body = request.get_json(silent=True) or {}
        sess, p = load_session(body.get('session_id'), uid)
        if not sess or sess['game'] != 'memory' or 'deck' not in p:
            return bad('Game expired or already submitted')
        if event_closed(sess['event_id']):
            return bad(msg('msg:not_open'), 409)
        i = body.get('card')
        if type(i) is not int or not 0 <= i < len(p['deck']) or i in p['matched'] or i == p['open']:
            return bad('Bad card')
        old = sess['payload']
        card = p['deck'][i]
        out = {'success': True, 'card': i, 'kind': card['kind'], 'text': card['text']}
        if p['open'] is None:
            p['open'] = i
        else:
            first, p['open'] = p['open'], None
            p['moves'] += 1
            if p['moves'] >= 500:
                return bad('Too many tries', 429)
            match = cards_match(p['deck'][first], card, p['stories'])
            if match:
                p['matched'] += [first, i]
            out.update(first=first, match=match, done=len(p['matched']) == len(p['deck']))
        out['moves'] = p['moves']
        if not save_payload(body['session_id'], p, old):
            return bad('One card at a time', 409)
        return jsonify(out)

    def read_round(uid, body):
        """Shared by /check and /hint: returns (sess, payload, q, error_response)."""
        sess, p = load_session(body.get('session_id'), uid)
        if not sess or sess['game'] not in ('scramble', 'verse'):
            return None, None, None, bad('Game expired or already submitted')
        q = body.get('q')
        if not isinstance(q, int) or not 0 <= q < len(p.get('answers', [])):
            return None, None, None, bad('Bad question')
        return sess, p, q, None

    @app.route('/api/mini-app/games/check', methods=['POST'])
    def games_check():
        uid, err = who()
        if err:
            return err
        body = request.get_json(silent=True) or {}
        sess, p, q, e = read_round(uid, body)
        if e:
            return e
        if event_closed(sess['event_id']):
            return bad(msg('msg:not_open'), 409)
        old = sess['payload']
        answer = body.get('answer')
        if not _is_str_list(answer):
            return bad('Bad answer')
        if str(q) in p['solved']:
            return jsonify({'success': True, 'ok': True, 'points': 0, 'already': True})
        tries = p['tries'].get(str(q), 0) + 1
        if tries > MAX_TRIES:
            return bad('Too many tries', 429)
        p['tries'][str(q)] = tries
        game = sess['game']
        if answer == p['answers'][q]:
            assisted = q in p['hinted'] or (game == 'verse' and tries > 1)
            pts = round_points(game, assisted)
            p['solved'][str(q)] = pts
            p['last'] = max(1, int(sess['elapsed']))     # tie-break time if the game is never finished
            if not save_payload(body['session_id'], p, old):
                return bad('Try again', 409)
            return jsonify({'success': True, 'ok': True, 'points': pts})
        if not save_payload(body['session_id'], p, old):
            return bad('Try again', 409)
        return jsonify({'success': True, 'ok': False, 'points': 0})

    @app.route('/api/mini-app/games/hint', methods=['POST'])
    def games_hint():
        """Tells the player the next correct letter/word. (The gem cost is charged client-side.)"""
        uid, err = who()
        if err:
            return err
        body = request.get_json(silent=True) or {}
        sess, p, q, e = read_round(uid, body)
        if e:
            return e
        current = body.get('current')
        if not _is_str_list(current):
            return bad('Bad input')
        correct = p['answers'][q]
        pos = first_wrong_position(current, correct)
        if pos is None or str(q) in p['solved']:
            return bad('Nothing to hint')
        if q not in p['hinted']:
            p['hinted'].append(q)
            if not save_payload(body['session_id'], p, sess['payload']):
                return bad('Try again', 409)
        return jsonify({'success': True, 'pos': pos, 'value': correct[pos]})

    @app.route('/api/mini-app/games/submit', methods=['POST'])
    def games_submit():
        uid, err = who()
        if err:
            return err
        body = request.get_json(silent=True) or {}
        sid = str(body.get('session_id') or '')
        open_sess, open_p = load_session(sid, uid)
        if open_sess and open_sess['game'] == 'memory' and 'deck' in open_p \
                and len(open_p['matched']) < len(open_p['deck']):
            return bad('Find all the pairs first')
        # claim the session atomically: a session can be scored exactly once
        sess = db_fetch_one("""UPDATE game_sessions SET finished = TRUE
                               WHERE session_id=%s AND user_id=%s AND finished = FALSE
                                 AND started_at > LOCALTIMESTAMP - make_interval(mins => %s)
                               RETURNING game, payload,
                                 EXTRACT(EPOCH FROM (LOCALTIMESTAMP - started_at))::int AS elapsed""",
                            (sid, uid, SESSION_TTL_MIN))
        if not sess:
            return bad('Game expired or already submitted')
        game, p = sess['game'], json.loads(sess['payload'])
        elapsed = max(1, int(sess['elapsed']))

        if game in ('scramble', 'verse'):
            total = len(p['picked'])
            correct = len(p['solved'])
            pts = sum(p['solved'].values())
            if elapsed < MIN_SECS_PER_ROUND * correct:       # skipping quickly is fine, solving that fast is not
                return bad('That was too fast to be real')
        elif game == 'surf':
            total = p['words']
            correct = max(0, min(total, body['boss'])) if type(body.get('boss')) is int else 0
            won = body.get('won') is True
            if won and elapsed < p['letters']:          # riding and spelling a verse takes far longer than this
                return bad('That was too fast to be real')
            pts = surf_points(p['level'], total, body.get('ride'), body.get('boss'), body.get('hits'),
                              body.get('coins'), won)
        else:
            n = len(p.get('stories', []))
            total, correct = n, n
            pts = score_memory(p.get('moves', 0), n) if n else None
            if pts is None or elapsed < n:
                return bad('Invalid result')
        daily = p.get('level') == 'daily'
        mult = DAILY_MULT if daily else LEVEL_MULT.get(p.get('level'), 1.0)
        if game == 'surf':
            mult = 1.0                                                # SURF_POINTS already differ by level
        pts = int(round(pts * mult))                                  # harder level, more points
        bonus = 0 if game == 'surf' and body.get('won') is not True else speed_bonus(game, pts, correct, elapsed)
        pts += bonus

        today_n = db_fetch_one("SELECT COUNT(*) AS n FROM game_scores WHERE user_id=%s "
                               "AND played_at::date = CURRENT_DATE", (uid,))
        if int(today_n['n']) >= DAILY_PLAY_CAP and not daily:
            pts = bonus = 0

        record_score(uid, game, pts, correct, total, elapsed, p.get('event_id'))
        return jsonify({'success': True, 'points': pts, 'bonus': bonus, 'correct': correct, 'total': total,
                        'secs': elapsed, 'hints': len(p.get('hinted', []))})

    @app.route('/api/mini-app/games/leaderboard', methods=['GET'])
    def games_leaderboard():
        uid, err = who()
        if err:
            return err
        scope = request.args.get('scope', 'weekly')
        where = f"s.week_start = {WEEK_START_SQL}" if scope == 'weekly' else "TRUE"
        friends = ""
        params = []
        if scope == 'friends':
            where = f"s.week_start = {WEEK_START_SQL}"
            friends = ("AND (s.user_id = %s OR s.user_id IN "
                       "(SELECT followed_id FROM followers WHERE follower_id = %s))")
            params = [uid, uid]
        rows = db_fetch_all(f"""
            SELECT s.user_id, u.anonymous_name, u.avatar_emoji, u.sex, u.weekly_badge,
                   SUM(s.points) AS pts, COUNT(*) AS games
            FROM game_scores s JOIN users u ON u.user_id = s.user_id
            WHERE {where} {friends}
              AND COALESCE(u.is_banned, FALSE) = FALSE
              AND COALESCE(u.hide_aura, FALSE) = FALSE
            GROUP BY s.user_id, u.anonymous_name, u.avatar_emoji, u.sex, u.weekly_badge
            ORDER BY pts DESC, s.user_id
            LIMIT 20""", tuple(params)) or []
        data = [{'rank': i + 1, 'name': public_name(r['user_id'], r), 'avatar': r.get('avatar_emoji') or '',
                 'badge': r.get('weekly_badge') or '', 'points': int(r['pts']), 'games': int(r['games']),
                 'me': r['user_id'] == uid} for i, r in enumerate(rows)]
        return jsonify({'success': True, 'scope': scope, 'data': data})

    @app.route('/api/mini-app/games/daily', methods=['GET'])
    def games_daily():
        """Today's challenge: the same name question for everyone, changing every day."""
        uid, err = who()
        if err:
            return err
        r = daily_row()
        if not r:
            return jsonify({'success': True, 'data': None})
        done = db_fetch_one("SELECT 1 AS x FROM game_sessions WHERE user_id=%s AND daily_date=CURRENT_DATE "
                            "AND finished", (uid,))
        return jsonify({'success': True, 'data': {'clue': r['clue'], 'book': r['book'], 'done': bool(done)}})

    # ---------------- admin: question bank (always admin-only, even when the games are public)
    def admin():
        uid, err = verified_user(require_admin=True)
        if not err:
            ensure_schema()
        return uid, err

    @app.route('/api/mini-app/games/admin/questions', methods=['GET'])
    def games_admin_list():
        uid, err = admin()
        if err:
            return err
        rows = db_fetch_all("SELECT id, kind, level, answer, clue, book, active FROM game_questions "
                            "ORDER BY kind, id DESC") or []
        prot = protected_ids()
        return jsonify({'success': True, 'data': [dict(r, in_event=r['id'] in prot) for r in rows]})

    @app.route('/api/mini-app/games/admin/questions/import', methods=['POST'])
    def games_admin_import():
        """dry_run=true only previews.
        mode 'add' (default): questions that already exist (same kind + answer) are skipped.
        mode 'replace': for every kind+level found in the paste, those old questions that are NOT in the paste
        are removed (switched off instead when a running/upcoming competition uses them); same answers are refreshed."""
        uid, err = admin()
        if err:
            return err
        body = request.get_json(silent=True) or {}
        text = str(body.get('text') or '')[:100000]
        replace = body.get('mode') == 'replace'
        dry = bool(body.get('dry_run'))
        items, errors = parse_bulk(text)
        existing = {(r['kind'], r['answer']): r for r in
                    (db_fetch_all("SELECT id, kind, level, answer FROM game_questions") or [])}
        new = [i for i in items if (i['kind'], i['answer']) not in existing]
        dupes = [i for i in items if (i['kind'], i['answer']) in existing]
        kill, off = [], []
        if replace and items:
            groups = {(i['kind'], i['level']) for i in items}
            pasted = {(i['kind'], i['answer']) for i in items}
            prot = protected_ids()
            gone = [r for k, r in existing.items() if (r['kind'], r['level']) in groups and k not in pasted]
            kill = [r['id'] for r in gone if r['id'] not in prot]
            off = [r['id'] for r in gone if r['id'] in prot]
        if not dry:
            if kill:
                db_execute("DELETE FROM game_questions WHERE id = ANY(%s)", (kill,))
            if off:
                db_execute("UPDATE game_questions SET active=FALSE WHERE id = ANY(%s)", (off,))
            if replace:
                for i in dupes:
                    db_execute("UPDATE game_questions SET clue=%s, book=%s, level=%s, active=TRUE "
                               "WHERE kind=%s AND answer=%s", (i['clue'], i['book'], i['level'], i['kind'], i['answer']))
            for i in new:
                db_execute("INSERT INTO game_questions (kind, answer, clue, book, level) VALUES (%s,%s,%s,%s,%s) "
                           "ON CONFLICT DO NOTHING", (i['kind'], i['answer'], i['clue'], i['book'], i['level']))
        return jsonify({'success': True, 'new': new, 'dupes': dupes, 'mode': 'replace' if replace else 'add',
                        'removed': len(kill), 'kept_off': len(off),
                        'errors': [{'line': n, 'text': t[:160], 'reason': r} for n, t, r in errors],
                        'saved': 0 if dry else len(new)})

    @app.route('/api/mini-app/games/admin/questions/update', methods=['POST'])
    def games_admin_update():
        """One id (`id`) or many (`ids`). One of: delete | active (bool) | level | edit {answer, clue, book, level}."""
        uid, err = admin()
        if err:
            return err
        body = request.get_json(silent=True) or {}
        ids = [i for i in (body.get('ids') or []) if isinstance(i, int)][:500]
        if isinstance(body.get('id'), int):
            ids = [body['id']]
        if not ids:
            return bad('Nothing selected')
        if body.get('delete'):
            prot = protected_ids()
            kill, off = [i for i in ids if i not in prot], [i for i in ids if i in prot]
            if kill:
                db_execute("DELETE FROM game_questions WHERE id = ANY(%s)", (kill,))
            if off:                                   # used by a running/upcoming competition: switch off only
                db_execute("UPDATE game_questions SET active=FALSE WHERE id = ANY(%s)", (off,))
            return jsonify({'success': True, 'deleted': len(kill), 'kept_off': len(off)})
        if isinstance(body.get('active'), bool):
            db_execute("UPDATE game_questions SET active=%s WHERE id = ANY(%s)", (body['active'], ids))
        elif body.get('level') in LEVELS:
            db_execute("UPDATE game_questions SET level=%s WHERE id = ANY(%s)", (body['level'], ids))
        elif isinstance(body.get('edit'), dict) and len(ids) == 1:
            ed = body['edit']
            row = db_fetch_one("SELECT kind, answer, clue, book, level FROM game_questions WHERE id=%s", (ids[0],))
            if not row:
                return bad('Not found', 404)
            kind = row['kind']
            answer = str(ed.get('answer', row['answer'])).strip()
            clue = str(ed.get('clue', row['clue'])).strip()
            book = '' if kind != 'name' else str(ed.get('book', row['book'])).strip()
            level = ed.get('level', row['level'])
            if kind == 'verse':
                answer = ' '.join(verse_words(answer))
            if level not in LEVELS:
                return bad('Bad level')
            why = validate_item(kind, answer, clue, book)
            if why:
                return bad(why)
            if db_fetch_one("SELECT id FROM game_questions WHERE kind=%s AND answer=%s AND id<>%s",
                            (kind, answer, ids[0])):
                return bad('Another question already has this answer')
            db_execute("UPDATE game_questions SET answer=%s, clue=%s, book=%s, level=%s WHERE id=%s",
                       (answer, clue, book, level, ids[0]))
        else:
            return bad('Nothing to change')
        return jsonify({'success': True})

    @app.route('/api/mini-app/games/admin/texts', methods=['GET', 'POST'])
    def games_admin_texts():
        uid, err = admin()
        if err:
            return err
        ov = overrides()
        if request.method == 'GET':
            ui = [dict(i, current=ov.get(i['phrase'], '')) for i in page_catalog()]
            messages = [{'key': k, 'label': v[0], 'default': v[1], 'current': ov.get(k, ''), 'placeholders': v[2]}
                        for k, v in TEXT_DEFAULTS.items()]
            return jsonify({'success': True, 'ui': ui, 'messages': messages,
                            'changed': sum(1 for k in ov if k.startswith('msg:') or k in {i['phrase'] for i in page_catalog()})})
        body = request.get_json(silent=True) or {}
        if body.get('reset_all'):
            db_execute("DELETE FROM game_texts")
            return jsonify({'success': True})
        key, text = body.get('key'), body.get('text', '')
        if key in TEXT_DEFAULTS:
            if not str(text).strip() or str(text).strip() == TEXT_DEFAULTS[key][1]:
                db_execute("DELETE FROM game_texts WHERE phrase=%s", (key,))
                return jsonify({'success': True, 'current': ''})
            clean, why = check_template(key, text)
        elif key in {i['phrase'] for i in page_catalog()}:
            if not str(text).strip() or str(text).strip() == key:
                db_execute("DELETE FROM game_texts WHERE phrase=%s", (key,))
                return jsonify({'success': True, 'current': ''})
            clean, why = clean_replacement(text)
        else:
            return bad('Unknown text', 404)
        if why:
            return bad(why)
        db_execute("INSERT INTO game_texts (phrase, replacement) VALUES (%s,%s) "
                   "ON CONFLICT (phrase) DO UPDATE SET replacement = EXCLUDED.replacement", (key, clean))
        return jsonify({'success': True, 'current': clean})

    # ---------------- events (occasional competitions with a prize)
    @app.route('/api/mini-app/games/event', methods=['GET'])
    def games_event():
        """The live event, else the next upcoming one, else the latest finished one (for 7 days)."""
        uid, err = who()
        if err:
            return err
        ev = (live_event() or event_row(f"starts_at > {NOW_UTC}") or
              event_row(f"ends_at <= {NOW_UTC} AND ends_at > {NOW_UTC} - interval '7 days'",
                        order='ends_at DESC'))
        if not ev:
            return jsonify({'success': True, 'data': None})
        me = next((r for r in board_rows(ev, uid, limit=0) if r['me']), None)
        out = event_public(ev)
        out['me'] = {'rank': me['rank'], 'points': me['points']} if me else None
        out['played'] = played_in(ev['id'], uid)
        return jsonify({'success': True, 'data': out})

    @app.route('/api/mini-app/games/event/board', methods=['GET'])
    def games_event_board():
        uid, err = who()
        if err:
            return err
        ev = event_row("id=%s", (request.args.get('id', type=int),))
        if not ev:
            return bad('No such event', 404)
        rows = [{k: v for k, v in r.items() if k != 'uid'} for r in board_rows(ev, uid)]
        return jsonify({'success': True, 'event': event_public(ev), 'data': rows})

    def parse_utc(v):
        try:
            return datetime.fromisoformat(str(v).replace('Z', '+00:00')).astimezone(timezone.utc).replace(tzinfo=None)
        except Exception:
            return None

    @app.route('/api/mini-app/games/admin/events', methods=['GET', 'POST'])
    def games_admin_events():
        uid, err = admin()
        if err:
            return err
        if request.method == 'GET':
            rows = db_fetch_all("SELECT id FROM game_events ORDER BY starts_at DESC LIMIT 30") or []
            out = []
            for r in rows:
                ev = event_row("id=%s", (r['id'],))
                d = event_public(ev)
                d['excluded'] = ev['excluded']
                d['board'] = board_rows(ev, limit=10)
                d['counts'] = {g: len(ev['questions'].get(g, [])) for g in ev['games']}
                out.append(d)
            return jsonify({'success': True, 'data': out})
        body = request.get_json(silent=True) or {}
        title = str(body.get('title') or '').strip()[:80]
        prize = str(body.get('prize') or '').strip()[:300]
        start, end = parse_utc(body.get('starts_at')), parse_utc(body.get('ends_at'))
        games = [g for g in (body.get('games') or []) if g in GAME_KIND]
        if not title or not start or not end or not games:
            return bad('Fill in the name, start, end and at least one game')
        if end <= start:
            return bad('The end must be after the start')
        if db_fetch_one("SELECT id FROM game_events WHERE starts_at < %s AND ends_at > %s", (end, start)):
            return bad('Another event is already running at that time')
        level = body.get('level') if body.get('level') in LEVELS else 'medium'
        hold, questions = protected_ids(), {}
        for g in games:
            need, have = rounds(g, level), len(bank(GAME_KIND[g]))
            if have < need:
                return bad(f'Not enough questions switched on for {g}: need {need}, have {have}')
            questions[g] = [r['id'] for r in pick(GAME_KIND[g], level, need, hold)]
        db_execute("INSERT INTO game_events (title, prize, starts_at, ends_at, games, questions, level) "
                   "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                   (title, prize, start, end, json.dumps(games), json.dumps(questions), level))
        return jsonify({'success': True})

    @app.route('/api/mini-app/games/admin/events/update', methods=['POST'])
    def games_admin_event_update():
        uid, err = admin()
        if err:
            return err
        body = request.get_json(silent=True) or {}
        ev = event_row("id=%s", (body.get('id') if isinstance(body.get('id'), int) else -1,))
        if not ev:
            return bad('No such event', 404)
        act = body.get('action')
        if act == 'end_now':
            db_execute(f"UPDATE game_events SET ends_at = LEAST(ends_at, {NOW_UTC}) WHERE id=%s", (ev['id'],))
        elif act == 'delete':
            ended = db_fetch_one(f"SELECT 1 AS x FROM game_events WHERE id=%s AND ends_at <= {NOW_UTC}", (ev['id'],))
            if not ended and db_fetch_one("SELECT 1 AS x FROM game_scores WHERE event_id=%s LIMIT 1", (ev['id'],)):
                return bad('People are already playing this one. End it first, then you can delete it.')
            # an ended competition can go: players keep the points they earned, they just stop being "competition" scores
            db_execute("UPDATE game_scores SET event_id=NULL WHERE event_id=%s", (ev['id'],))
            db_execute("UPDATE game_sessions SET event_id=NULL WHERE event_id=%s", (ev['id'],))
            db_execute("DELETE FROM game_events WHERE id=%s", (ev['id'],))
        elif act == 'exclude' and str(body.get('user', '')).isdigit():
            ex = set(ev['excluded'])
            ex.symmetric_difference_update({str(body['user'])})   # tap again to include again
            db_execute("UPDATE game_events SET excluded=%s WHERE id=%s", (json.dumps(sorted(ex)), ev['id']))
        else:
            return bad('Unknown action')
        return jsonify({'success': True})

    @app.route('/api/mini-app/games/admin/events/announce', methods=['POST'])
    def games_admin_event_announce():
        """Posts the top places to the channel and messages each winner. Only once, only after it ended."""
        uid, err = admin()
        if err:
            return err
        body = request.get_json(silent=True) or {}
        ev = event_row(f"id=%s AND ends_at <= {NOW_UTC}", (body.get('id') if isinstance(body.get('id'), int) else -1,))
        if not ev:
            return bad('Event not found or not finished yet')
        if ev['announced_at']:
            return bad('Winners were already announced')
        if not send_message:
            return bad('Announcing is not set up on this server', 500)
        winners = [r for r in board_rows(ev, limit=50) if r['place'] and r['place'] <= PRIZE_PLACES]
        if not winners:
            return bad('Nobody has scored in this event yet')
        claimed = db_fetch_one(f"UPDATE game_events SET announced_at = {NOW_UTC} WHERE id=%s AND announced_at IS NULL "
                               f"RETURNING id", (ev['id'],))
        if not claimed:
            return bad('Winners were already announced')
        medal = {1: '🥇', 2: '🥈', 3: '🥉'}
        ov = overrides()
        lines = [msg('msg:channel_head', ov, True, title=ev['title']), ""]
        lines += [msg('msg:channel_winner', ov, True, medal=medal[w['place']], avatar=w['avatar'], name=w['name'],
                      points=w['points'], place=w['place']) for w in winners]
        if ev['prize']:
            lines += ["", msg('msg:channel_prize', ov, True, prize=ev['prize'])]
        lines += ["", msg('msg:channel_foot', ov, True)]
        posted = bool(channel_id) and bool((send_message(channel_id, "\n".join(lines)) or {}).get('ok'))
        dm_ok = 0
        for w in winners:
            r = send_message(w['uid'], msg('msg:dm', ov, True, title=ev['title'], medal=medal[w['place']], place=w['place'],
                                           points=w['points'], prize=ev['prize'] or 'ሽልማት'))
            dm_ok += bool((r or {}).get('ok'))
        admins = db_fetch_all("SELECT user_id FROM users WHERE is_admin = TRUE") or []
        esc = esc_html
        note = [f"🏆 {esc(ev['title'])} winners (to give prizes):"]
        note += [f"{medal[w['place']]} {esc(w['name'])} — {w['points']} pts — "
                 f"<a href=\"tg://user?id={w['uid']}\">open chat</a> · id <code>{w['uid']}</code>" for w in winners]
        for a in admins:
            send_message(a['user_id'], "\n".join(note))
        return jsonify({'success': True, 'posted': posted, 'messaged': dm_ok, 'winners': len(winners)})

    return app
