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
PAIRS = [['ዳንኤል', 'የአንበሶች ጉድጓድ'], ['ኖኅ', 'መርከብ ሠራ'], ['ዮናስ', 'በዓሣ ሆድ ሦስት ቀን'],
         ['ዳዊት', 'ጎልያድን ድል ነሣ'], ['አስቴር', 'ሕዝቧን አዳነች'], ['ሙሴ', 'ባሕሩን ከፈለ']]
MEMORY_PAIRS = 6          # pairs per memory game
NAME_ROUNDS, VERSE_ROUNDS = 5, 3   # questions per game, picked at random from the bank
KINDS = ('name', 'verse', 'pair')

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


def name_letters(name):
    """Ethiopic letters are one character each, so a name splits into its letters directly."""
    return [c for c in str(name) if not c.isspace()]


def verse_words(text):
    return str(text).split()


KIND_WORDS = {'name': 'name', 'ስም': 'name', 'verse': 'verse', 'ጥቅስ': 'verse', 'pair': 'pair', 'ጥንድ': 'pair'}


def parse_bulk(text):
    """Parse pasted lines like
         NAME  | ዘኬዎስ | ኢየሱስን ለማየት በሾላ ዛፍ ላይ የወጣ ቀራጭ። | ሉቃስ
         VERSE | መዝሙር 23፥1 | እግዚአብሔር እረኛዬ ነው፤ የሚያሳጣኝም የለም።
         PAIR  | ዳንኤል | የአንበሶች ጉድጓድ
    Blank lines, '#' comments, list bullets/numbers and ``` fences are ignored.
    Returns (items, errors): items are dicts {kind, answer, clue, book}; errors are (line_no, text, reason)."""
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
        if kind == 'name':
            if len(parts) < 3:
                errors.append((n, raw.strip(), 'NAME needs: NAME | name | clue | book')); continue
            answer, clue, book = parts[1], parts[2], (parts[3] if len(parts) > 3 else '')
            k = len(name_letters(answer))
            if not 2 <= k <= 10:
                errors.append((n, raw.strip(), 'Name must be 2 to 10 letters')); continue
            if answer in clue:
                errors.append((n, raw.strip(), 'The clue gives the name away')); continue
        elif kind == 'verse':
            if len(parts) < 3:
                errors.append((n, raw.strip(), 'VERSE needs: VERSE | reference | verse text')); continue
            book, clue, answer = '', parts[1], ' '.join(verse_words(parts[2]))
            w = verse_words(answer)
            if not 3 <= len(w) <= 16 or any(len(x) > 38 for x in w):
                errors.append((n, raw.strip(), 'Verse must be 3 to 16 words')); continue
        else:
            if len(parts) < 3:
                errors.append((n, raw.strip(), 'PAIR needs: PAIR | name | short story')); continue
            answer, clue, book = parts[1], parts[2], ''
            if not answer or not clue or len(answer) > 20 or len(clue) > 30:
                errors.append((n, raw.strip(), 'Keep the name under 20 and the story under 30 characters')); continue
        if not clue or len(clue) > 200:
            errors.append((n, raw.strip(), 'Clue/reference is empty or too long')); continue
        if (kind, answer) in seen:
            errors.append((n, raw.strip(), 'Repeated in this paste')); continue
        seen.add((kind, answer))
        items.append({'kind': kind, 'answer': answer, 'clue': clue, 'book': book})
    return items, errors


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
                if not db_fetch_one("SELECT 1 AS x FROM game_questions LIMIT 1"):
                    seed = ([('name', ''.join(q['a']), q['clue'], q['book']) for q in NAMES] +
                            [('verse', ' '.join(v['w']), v['ref'], '') for v in VERSES] +
                            [('pair', a, b, '') for a, b in PAIRS])
                    for row in seed:
                        db_execute("INSERT INTO game_questions (kind, answer, clue, book) VALUES (%s,%s,%s,%s) "
                                   "ON CONFLICT DO NOTHING", row)
                _ready['ok'] = True

    def bank(kind):
        return db_fetch_all("SELECT id, answer, clue, book FROM game_questions WHERE kind=%s AND active "
                            "ORDER BY id", (kind,)) or []

    def scrambled(seq):
        out = seq[:]
        for _ in range(20):
            if len(out) < 2 or out != seq:
                break
            random.shuffle(out)
        return out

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

        questions, picked, answers, pairs = [], [], [], []
        if game == 'scramble':
            rows = bank('name')
            for r in random.sample(rows, min(NAME_ROUNDS, len(rows))):
                ans = name_letters(r['answer'])
                picked.append(r['id']); answers.append(ans)
                questions.append({'letters': scrambled(ans), 'clue': r['clue'], 'book': r['book']})
        elif game == 'verse':
            rows = bank('verse')
            for r in random.sample(rows, min(VERSE_ROUNDS, len(rows))):
                ans = verse_words(r['answer'])
                picked.append(r['id']); answers.append(ans)
                questions.append({'ref': r['clue'], 'words': scrambled(ans)})
        else:
            rows = bank('pair')
            if len(rows) < MEMORY_PAIRS:
                rows = [{'id': -i, 'answer': a, 'clue': b} for i, (a, b) in enumerate(PAIRS, 1)]
            pairs = [[str(r['id']), r['answer'], r['clue']] for r in random.sample(rows, MEMORY_PAIRS)]
        if game != 'memory' and not questions:
            return bad('No questions yet. Ask an admin to add some.', 503)

        sid = uuid.uuid4().hex
        payload = {'picked': picked, 'answers': answers, 'solved': {}, 'hinted': [], 'tries': {}}
        db_execute("INSERT INTO game_sessions (session_id, user_id, game, payload) VALUES (%s,%s,%s,%s)",
                   (sid, uid, game, json.dumps(payload)))
        return jsonify({'success': True, 'session_id': sid, 'questions': questions, 'pairs': pairs})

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
        correct = p['answers'][q]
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

    @app.route('/api/mini-app/games/daily', methods=['GET'])
    def games_daily():
        """Today's challenge: the same name question for everyone, changing every day."""
        uid, err = who()
        if err:
            return err
        rows = bank('name')
        if not rows:
            return jsonify({'success': True, 'data': None})
        r = rows[db_fetch_one("SELECT (CURRENT_DATE - DATE '2024-01-01') AS d")['d'] % len(rows)]
        return jsonify({'success': True, 'data': {'clue': r['clue'], 'book': r['book']}})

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
        rows = db_fetch_all("SELECT id, kind, answer, clue, book, active FROM game_questions "
                            "ORDER BY kind, id DESC") or []
        return jsonify({'success': True, 'data': [dict(r) for r in rows]})

    @app.route('/api/mini-app/games/admin/questions/import', methods=['POST'])
    def games_admin_import():
        """dry_run=true only previews. Existing questions (same kind + answer) are skipped, not changed."""
        uid, err = admin()
        if err:
            return err
        body = request.get_json(silent=True) or {}
        text = str(body.get('text') or '')[:100000]
        items, errors = parse_bulk(text)
        existing = {(r['kind'], r['answer']) for r in (db_fetch_all("SELECT kind, answer FROM game_questions") or [])}
        new = [i for i in items if (i['kind'], i['answer']) not in existing]
        dupes = [i for i in items if (i['kind'], i['answer']) in existing]
        if not body.get('dry_run'):
            for i in new:
                db_execute("INSERT INTO game_questions (kind, answer, clue, book) VALUES (%s,%s,%s,%s) "
                           "ON CONFLICT DO NOTHING", (i['kind'], i['answer'], i['clue'], i['book']))
        return jsonify({'success': True, 'new': new, 'dupes': dupes,
                        'errors': [{'line': n, 'text': t[:160], 'reason': r} for n, t, r in errors],
                        'saved': 0 if body.get('dry_run') else len(new)})

    @app.route('/api/mini-app/games/admin/questions/update', methods=['POST'])
    def games_admin_update():
        uid, err = admin()
        if err:
            return err
        body = request.get_json(silent=True) or {}
        qid = body.get('id')
        if not isinstance(qid, int):
            return bad('Bad id')
        if body.get('delete'):
            db_execute("DELETE FROM game_questions WHERE id=%s", (qid,))
        elif isinstance(body.get('active'), bool):
            db_execute("UPDATE game_questions SET active=%s WHERE id=%s", (body['active'], qid))
        else:
            return bad('Nothing to change')
        return jsonify({'success': True})

    return app
