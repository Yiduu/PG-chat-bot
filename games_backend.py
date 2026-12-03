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
  * Gems, hearts, the daily gift and the 7-day streak stay client-side conveniences. They never
    touch leaderboard points.
"""
import hashlib
import json
import os
import random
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
MEMORY_PAIRS = 6          # the memory game has 6 pairs (see PAIRS in games.html)

GAMES = ('scramble', 'memory', 'verse')
PTS_SCRAMBLE, PTS_SCRAMBLE_HINT = 20, 15
PTS_VERSE, PTS_VERSE_HINT = 40, 25     # 25 when the verse needed a retry or a hint
MEMORY_MAX, MEMORY_MIN = 60, 20
MIN_SECS_PER_ROUND = 2            # faster than this is a bot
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
    "CREATE INDEX IF NOT EXISTS idx_game_sessions_user ON game_sessions (user_id, started_at)",
]

WEEK_START_SQL = "date_trunc('week', LOCALTIMESTAMP)::date"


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


def correct_answer(game, q_idx):
    return NAMES[q_idx]['a'] if game == 'scramble' else VERSES[q_idx]['w']


def first_wrong_position(current, correct):
    """Index of the first slot that is empty or wrong (None when the whole answer is right)."""
    for i, c in enumerate(correct):
        if i >= len(current) or current[i] != c:
            return i
    return None


def score_memory(moves):
    """Perfect play is MEMORY_PAIRS moves. Every extra move costs 2 points, floor MEMORY_MIN."""
    if moves < MEMORY_PAIRS:
        return None                     # impossible
    return max(MEMORY_MIN, MEMORY_MAX - (moves - MEMORY_PAIRS) * 2)


def _is_str_list(v):
    return isinstance(v, list) and len(v) < 40 and all(x is None or (isinstance(x, str) and len(x) < 40) for x in v)


# ------------------------------------------------------------------ routes
def register(app, db_execute, db_fetch_one, db_fetch_all, verified_user, get_user_cached):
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
                _ready['ok'] = True

    def who():
        uid, err = verified_user(require_admin=not public)
        if not err:
            ensure_schema()
        return uid, err

    def load_session(sid, uid):
        row = db_fetch_one("""SELECT game, payload, finished,
                                     EXTRACT(EPOCH FROM (LOCALTIMESTAMP - started_at))::int AS elapsed
                              FROM game_sessions
                              WHERE session_id=%s AND user_id=%s
                                AND started_at > LOCALTIMESTAMP - make_interval(mins => %s)""",
                           (str(sid or ''), uid, SESSION_TTL_MIN))
        if not row or row['finished']:
            return None, None
        return row, json.loads(row['payload'])

    def save_payload(sid, p):
        db_execute("UPDATE game_sessions SET payload=%s WHERE session_id=%s", (json.dumps(p), sid))

    def bad(msg, code=400):
        return jsonify({'success': False, 'error': msg}), code

    def profile_row(uid):
        db_execute("INSERT INTO game_profiles (user_id) VALUES (%s) ON CONFLICT DO NOTHING", (uid,))

    @app.route('/api/mini-app/games/access', methods=['GET'], endpoint='games_access_v2')
    def games_access():
        uid, err = who()
        if err:
            return err
        return jsonify({'success': True, 'admin': not public})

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

    @app.route('/api/mini-app/games/start', methods=['POST'])
    def games_start():
        uid, err = who()
        if err:
            return err
        game = (request.get_json(silent=True) or {}).get('game')
        if game not in GAMES:
            return bad('Unknown game')
        n = db_fetch_one("SELECT COUNT(*) AS n FROM game_sessions WHERE user_id=%s "
                         "AND started_at > LOCALTIMESTAMP - interval '1 day'", (uid,))
        if int(n['n']) >= DAILY_PLAY_CAP * 3:
            return bad('Too many games today. Come back tomorrow!', 429)

        questions, picked = [], []
        if game == 'scramble':
            picked = random.sample(range(len(NAMES)), len(NAMES))
            for i in picked:
                letters = NAMES[i]['a'][:]
                while len(letters) > 1 and letters == NAMES[i]['a']:
                    random.shuffle(letters)
                questions.append({'letters': letters, 'clue': NAMES[i]['clue'], 'book': NAMES[i]['book']})
        elif game == 'verse':
            picked = random.sample(range(len(VERSES)), len(VERSES))
            for i in picked:
                words = VERSES[i]['w'][:]
                while len(words) > 1 and words == VERSES[i]['w']:
                    random.shuffle(words)
                questions.append({'ref': VERSES[i]['ref'], 'words': words})

        sid = uuid.uuid4().hex
        payload = {'picked': picked, 'solved': {}, 'hinted': [], 'tries': {}}
        db_execute("INSERT INTO game_sessions (session_id, user_id, game, payload) VALUES (%s,%s,%s,%s)",
                   (sid, uid, game, json.dumps(payload)))
        return jsonify({'success': True, 'session_id': sid, 'questions': questions})

    def read_round(uid, body):
        """Shared by /check and /hint: returns (sess, payload, q, error_response)."""
        sess, p = load_session(body.get('session_id'), uid)
        if not sess or sess['game'] not in ('scramble', 'verse'):
            return None, None, None, bad('Game expired or already submitted')
        q = body.get('q')
        if not isinstance(q, int) or not 0 <= q < len(p['picked']):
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
        if answer == correct_answer(game, p['picked'][q]):
            assisted = q in p['hinted'] or (game == 'verse' and tries > 1)
            pts = round_points(game, assisted)
            p['solved'][str(q)] = pts
            save_payload(body['session_id'], p)
            return jsonify({'success': True, 'ok': True, 'points': pts})
        save_payload(body['session_id'], p)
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
        correct = correct_answer(sess['game'], p['picked'][q])
        pos = first_wrong_position(current, correct)
        if pos is None or str(q) in p['solved']:
            return bad('Nothing to hint')
        if q not in p['hinted']:
            p['hinted'].append(q)
            save_payload(body['session_id'], p)
        return jsonify({'success': True, 'pos': pos, 'value': correct[pos]})

    @app.route('/api/mini-app/games/submit', methods=['POST'])
    def games_submit():
        uid, err = who()
        if err:
            return err
        body = request.get_json(silent=True) or {}
        sid = str(body.get('session_id') or '')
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
            if elapsed < MIN_SECS_PER_ROUND * total:
                return bad('That was too fast to be real')
        else:
            moves = body.get('moves')
            total, correct = MEMORY_PAIRS, MEMORY_PAIRS
            pts = score_memory(moves) if isinstance(moves, int) and moves < 500 else None
            if pts is None or elapsed < MEMORY_PAIRS * 2:
                return bad('Invalid result')

        today_n = db_fetch_one("SELECT COUNT(*) AS n FROM game_scores WHERE user_id=%s "
                               "AND played_at::date = CURRENT_DATE", (uid,))
        if int(today_n['n']) >= DAILY_PLAY_CAP:
            pts = 0

        profile_row(uid)
        if pts:
            db_execute(f"INSERT INTO game_scores (user_id, game, points, correct, total, secs, week_start) "
                       f"VALUES (%s,%s,%s,%s,%s,%s,{WEEK_START_SQL})",
                       (uid, game, pts, correct, total, elapsed))
        db_execute("UPDATE game_profiles SET total_points = total_points + %s, games_played = games_played + 1 "
                   "WHERE user_id=%s", (pts, uid))
        return jsonify({'success': True, 'points': pts, 'correct': correct, 'total': total,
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

    return app
