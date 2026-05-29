import os
import uuid
import sys
from datetime import datetime
from functools import wraps

from flask import (
    Flask, render_template, request, jsonify,
    redirect, url_for, session, send_from_directory
)
from PIL import Image

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get('DATA_DIR', os.path.join(BASE_DIR, 'data'))

app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY', 'physics-quiz-secret-key-change-in-production')
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024

ADMIN_PASSWORD = os.environ.get('ADMIN_PASSWORD', 'admin123')
UPLOAD_FOLDER = os.path.join(DATA_DIR, 'uploads')
DATABASE = os.path.join(DATA_DIR, 'physics_quiz.db')

os.makedirs(UPLOAD_FOLDER, exist_ok=True)

# ─── Database helpers ───────────────────────────────────────────

def get_db():
    import sqlite3
    conn = sqlite3.connect(DATABASE)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db():
    conn = get_db()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS branches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL,
            display_order INTEGER DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS difficulty_levels (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            level TEXT UNIQUE NOT NULL,
            description TEXT NOT NULL,
            sort_order INTEGER DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS knowledge_points (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            branch_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            FOREIGN KEY (branch_id) REFERENCES branches(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS questions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            image_filename TEXT NOT NULL,
            original_filename TEXT NOT NULL,
            branch_id INTEGER NOT NULL,
            difficulty_id INTEGER NOT NULL,
            knowledge_point_id INTEGER,
            description TEXT DEFAULT '',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (branch_id) REFERENCES branches(id),
            FOREIGN KEY (difficulty_id) REFERENCES difficulty_levels(id),
            FOREIGN KEY (knowledge_point_id) REFERENCES knowledge_points(id) ON DELETE SET NULL
        );
    """)

    cur = conn.execute("SELECT COUNT(*) FROM branches")
    if cur.fetchone()[0] == 0:
        branches = ['力学', '电磁学', '光学', '热学', '声学', '原子物理', '近代物理']
        for i, b in enumerate(branches):
            conn.execute("INSERT INTO branches (name, display_order) VALUES (?, ?)", (b, i))

    cur = conn.execute("SELECT COUNT(*) FROM difficulty_levels")
    if cur.fetchone()[0] == 0:
        levels = [
            ('C', '基础型题型', 1),
            ('B', '中等题型', 2),
            ('A', '拔高题型', 3),
        ]
        for l, desc, order in levels:
            conn.execute(
                "INSERT INTO difficulty_levels (level, description, sort_order) VALUES (?, ?, ?)",
                (l, desc, order)
            )

    conn.commit()
    conn.close()


def dictify(row):
    if row is None:
        return None
    return dict(row)


# ─── Image processing ───────────────────────────────────────────

# Prevent decompression bombs (max 50 million pixels)
Image.MAX_IMAGE_PIXELS = 50_000_000

ALLOWED_MAGIC_BYTES = {
    b'\xff\xd8\xff': 'jpeg',
    b'\x89PNG\r\n\x1a\n': 'png',
    b'GIF87a': 'gif',
    b'GIF89a': 'gif',
    b'RIFF': 'webp',  # WEBP starts with RIFF
    b'BM': 'bmp',
}


def is_valid_image(file):
    header = file.read(16)
    file.seek(0)
    for magic, name in ALLOWED_MAGIC_BYTES.items():
        if header.startswith(magic):
            return True
    return False


def process_image(file, prefix='img'):
    if not is_valid_image(file):
        raise ValueError('不支持的文件格式，请上传图片文件')

    img = Image.open(file)
    if img.mode in ('RGBA', 'P'):
        img = img.convert('RGB')
    max_dim = 1920
    if max(img.size) > max_dim:
        ratio = max_dim / max(img.size)
        new_size = (int(img.size[0] * ratio), int(img.size[1] * ratio))
        img = img.resize(new_size, Image.LANCZOS)
    filename = f"{prefix}_{uuid.uuid4().hex[:12]}.webp"
    filepath = os.path.join(UPLOAD_FOLDER, filename)
    img.save(filepath, 'WEBP', quality=82, method=6)
    return filename


# ─── Auth decorator ─────────────────────────────────────────────

def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get('admin_logged_in'):
            return redirect(url_for('admin_login'))
        return f(*args, **kwargs)
    return decorated


# ─── Public routes (student browse) ─────────────────────────────

@app.route('/')
def index():
    return render_template('index.html')


@app.route('/api/branches')
def api_branches():
    conn = get_db()
    rows = conn.execute(
        "SELECT * FROM branches ORDER BY display_order"
    ).fetchall()
    conn.close()
    return jsonify([dictify(r) for r in rows])


@app.route('/api/difficulties')
def api_difficulties():
    conn = get_db()
    rows = conn.execute(
        "SELECT * FROM difficulty_levels ORDER BY sort_order"
    ).fetchall()
    conn.close()
    return jsonify([dictify(r) for r in rows])


@app.route('/api/knowledge-points/<int:branch_id>')
def api_knowledge_points(branch_id):
    conn = get_db()
    rows = conn.execute(
        "SELECT * FROM knowledge_points WHERE branch_id = ? ORDER BY name",
        (branch_id,)
    ).fetchall()
    conn.close()
    return jsonify([dictify(r) for r in rows])


@app.route('/api/questions')
def api_questions():
    branch_id = request.args.get('branch_id', type=int)
    difficulty_id = request.args.get('difficulty_id', type=int)
    knowledge_point_id = request.args.get('knowledge_point_id', type=int)

    query = """
        SELECT q.id, q.image_filename, q.original_filename, q.description,
               q.created_at, b.name AS branch_name, d.level AS difficulty_level,
               d.description AS difficulty_desc, kp.name AS knowledge_point_name
        FROM questions q
        JOIN branches b ON q.branch_id = b.id
        JOIN difficulty_levels d ON q.difficulty_id = d.id
        LEFT JOIN knowledge_points kp ON q.knowledge_point_id = kp.id
        WHERE 1=1
    """
    params = []

    if branch_id:
        query += " AND q.branch_id = ?"
        params.append(branch_id)
    if difficulty_id:
        query += " AND q.difficulty_id = ?"
        params.append(difficulty_id)
    if knowledge_point_id:
        query += " AND q.knowledge_point_id = ?"
        params.append(knowledge_point_id)

    query += " ORDER BY q.created_at DESC"

    conn = get_db()
    rows = conn.execute(query, params).fetchall()
    conn.close()
    return jsonify([dictify(r) for r in rows])


# ─── Serve uploaded images ──────────────────────────────────────

@app.route('/uploads/<filename>')
def uploaded_file(filename):
    return send_from_directory(UPLOAD_FOLDER, filename)


# ─── Admin auth routes ──────────────────────────────────────────

@app.route('/admin/login', methods=['GET', 'POST'])
def admin_login():
    if request.method == 'POST':
        pwd = request.form.get('password', '')
        if pwd == ADMIN_PASSWORD:
            session['admin_logged_in'] = True
            return redirect(url_for('admin_dashboard'))
        return render_template('admin/login.html', error='密码错误')
    return render_template('admin/login.html', error=None)


@app.route('/admin/logout')
def admin_logout():
    session.pop('admin_logged_in', None)
    return redirect(url_for('index'))


# ─── Admin dashboard ────────────────────────────────────────────

@app.route('/admin')
@admin_required
def admin_dashboard():
    conn = get_db()
    question_count = conn.execute("SELECT COUNT(*) FROM questions").fetchone()[0]
    branch_count = conn.execute("SELECT COUNT(*) FROM branches").fetchone()[0]
    kp_count = conn.execute("SELECT COUNT(*) FROM knowledge_points").fetchone()[0]
    conn.close()
    return render_template(
        'admin/dashboard.html',
        question_count=question_count,
        branch_count=branch_count,
        kp_count=kp_count
    )


@app.route('/admin/questions')
@admin_required
def admin_questions():
    conn = get_db()
    questions = conn.execute("""
        SELECT q.*, b.name AS branch_name, d.level AS difficulty_level,
               d.description AS difficulty_desc, kp.name AS knowledge_point_name
        FROM questions q
        JOIN branches b ON q.branch_id = b.id
        JOIN difficulty_levels d ON q.difficulty_id = d.id
        LEFT JOIN knowledge_points kp ON q.knowledge_point_id = kp.id
        ORDER BY q.created_at DESC
    """).fetchall()
    branches = conn.execute("SELECT * FROM branches ORDER BY display_order").fetchall()
    difficulties = conn.execute("SELECT * FROM difficulty_levels ORDER BY sort_order").fetchall()
    conn.close()
    return render_template(
        'admin/questions.html',
        questions=[dictify(q) for q in questions],
        branches=[dictify(b) for b in branches],
        difficulties=[dictify(d) for d in difficulties]
    )


@app.route('/admin/questions/upload', methods=['POST'])
@admin_required
def admin_upload():
    image = request.files.get('image')
    if not image or image.filename == '':
        return jsonify({'error': '请选择图片'}), 400

    branch_id = request.form.get('branch_id', type=int)
    difficulty_id = request.form.get('difficulty_id', type=int)
    knowledge_point_id = request.form.get('knowledge_point_id', type=int)
    description = request.form.get('description', '')

    if not branch_id or not difficulty_id:
        return jsonify({'error': '请选择分支和难度等级'}), 400

    conn = get_db()
    conn.execute(
        "INSERT INTO questions (image_filename, original_filename, branch_id, difficulty_id, knowledge_point_id, description) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        ('pending', image.filename, branch_id, difficulty_id, knowledge_point_id, description)
    )
    qid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    image.seek(0)
    try:
        filename = process_image(image, prefix=f"q{qid}")
    except ValueError as e:
        conn.execute("DELETE FROM questions WHERE id = ?", (qid,))
        conn.commit()
        conn.close()
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        conn.execute("DELETE FROM questions WHERE id = ?", (qid,))
        conn.commit()
        conn.close()
        return jsonify({'error': f'图片处理失败: {str(e)}'}), 500

    conn.execute(
        "UPDATE questions SET image_filename = ? WHERE id = ?",
        (filename, qid)
    )
    conn.commit()
    conn.close()

    return jsonify({'success': True, 'id': qid})


@app.route('/admin/questions/<int:qid>', methods=['GET'])
@admin_required
def admin_get_question(qid):
    conn = get_db()
    q = conn.execute("SELECT * FROM questions WHERE id = ?", (qid,)).fetchone()
    conn.close()
    if not q:
        return jsonify({'error': '题目不存在'}), 404
    return jsonify(dictify(q))


@app.route('/admin/questions/<int:qid>/edit', methods=['POST'])
@admin_required
def admin_edit_question(qid):
    conn = get_db()
    q = conn.execute("SELECT * FROM questions WHERE id = ?", (qid,)).fetchone()
    if not q:
        conn.close()
        return jsonify({'error': '题目不存在'}), 404

    branch_id = request.form.get('branch_id', type=int) or q['branch_id']
    difficulty_id = request.form.get('difficulty_id', type=int) or q['difficulty_id']
    knowledge_point_id = request.form.get('knowledge_point_id', type=int)
    description = request.form.get('description', '')

    image = request.files.get('image')
    if image and image.filename != '':
        old_path = os.path.join(UPLOAD_FOLDER, q['image_filename'])
        if os.path.exists(old_path):
            os.remove(old_path)
        image.seek(0)
        try:
            filename = process_image(image, prefix=f"q{qid}")
        except ValueError as e:
            conn.close()
            return jsonify({'error': str(e)}), 400
        except Exception as e:
            conn.close()
            return jsonify({'error': f'图片处理失败: {str(e)}'}), 500
        conn.execute(
            "UPDATE questions SET image_filename = ?, original_filename = ?, branch_id = ?, "
            "difficulty_id = ?, knowledge_point_id = ?, description = ? WHERE id = ?",
            (filename, image.filename, branch_id, difficulty_id, knowledge_point_id, description, qid)
        )
    else:
        conn.execute(
            "UPDATE questions SET branch_id = ?, difficulty_id = ?, knowledge_point_id = ?, description = ? WHERE id = ?",
            (branch_id, difficulty_id, knowledge_point_id, description, qid)
        )

    conn.commit()
    conn.close()
    return jsonify({'success': True})


@app.route('/admin/questions/<int:qid>/delete', methods=['POST'])
@admin_required
def admin_delete_question(qid):
    conn = get_db()
    q = conn.execute("SELECT * FROM questions WHERE id = ?", (qid,)).fetchone()
    if not q:
        conn.close()
        return jsonify({'error': '题目不存在'}), 404

    filepath = os.path.join(UPLOAD_FOLDER, q['image_filename'])
    if os.path.exists(filepath):
        os.remove(filepath)

    conn.execute("DELETE FROM questions WHERE id = ?", (qid,))
    conn.commit()
    conn.close()
    return jsonify({'success': True})


# ─── Admin: branches management ─────────────────────────────────

@app.route('/admin/branches')
@admin_required
def admin_branches():
    conn = get_db()
    branches = conn.execute("SELECT * FROM branches ORDER BY display_order").fetchall()
    conn.close()
    return render_template('admin/branches.html', branches=[dictify(b) for b in branches])


@app.route('/admin/branches/add', methods=['POST'])
@admin_required
def admin_add_branch():
    name = request.form.get('name', '').strip()
    if not name:
        return jsonify({'error': '分支名称不能为空'}), 400
    conn = get_db()
    try:
        conn.execute("INSERT INTO branches (name) VALUES (?)", (name,))
        conn.commit()
        return jsonify({'success': True, 'id': conn.execute("SELECT last_insert_rowid()").fetchone()[0]})
    except Exception as e:
        return jsonify({'error': str(e)}), 400
    finally:
        conn.close()


@app.route('/admin/branches/<int:bid>/delete', methods=['POST'])
@admin_required
def admin_delete_branch(bid):
    conn = get_db()
    q_count = conn.execute(
        "SELECT COUNT(*) FROM questions WHERE branch_id = ?", (bid,)
    ).fetchone()[0]
    kp_count = conn.execute(
        "SELECT COUNT(*) FROM knowledge_points WHERE branch_id = ?", (bid,)
    ).fetchone()[0]
    if q_count > 0 or kp_count > 0:
        conn.close()
        return jsonify({
            'error': f'该分支下有 {q_count} 道题目和 {kp_count} 个知识点，请先移动或删除它们再删除分支'
        }), 400
    conn.execute("DELETE FROM branches WHERE id = ?", (bid,))
    conn.commit()
    conn.close()
    return jsonify({'success': True})


# ─── Admin: knowledge points management ────────────────────────

@app.route('/admin/knowledge-points')
@admin_required
def admin_knowledge_points():
    conn = get_db()
    kps = conn.execute("""
        SELECT kp.*, b.name AS branch_name
        FROM knowledge_points kp
        JOIN branches b ON kp.branch_id = b.id
        ORDER BY b.display_order, kp.name
    """).fetchall()
    branches = conn.execute("SELECT * FROM branches ORDER BY display_order").fetchall()
    conn.close()
    return render_template(
        'admin/knowledge_points.html',
        knowledge_points=[dictify(k) for k in kps],
        branches=[dictify(b) for b in branches]
    )


@app.route('/admin/knowledge-points/add', methods=['POST'])
@admin_required
def admin_add_knowledge_point():
    branch_id = request.form.get('branch_id', type=int)
    name = request.form.get('name', '').strip()
    if not branch_id or not name:
        return jsonify({'error': '请选择分支并填写知识点名称'}), 400
    conn = get_db()
    try:
        conn.execute(
            "INSERT INTO knowledge_points (branch_id, name) VALUES (?, ?)",
            (branch_id, name)
        )
        conn.commit()
        return jsonify({'success': True, 'id': conn.execute("SELECT last_insert_rowid()").fetchone()[0]})
    except Exception as e:
        return jsonify({'error': str(e)}), 400
    finally:
        conn.close()


@app.route('/admin/knowledge-points/<int:kpid>/delete', methods=['POST'])
@admin_required
def admin_delete_knowledge_point(kpid):
    conn = get_db()
    conn.execute("DELETE FROM knowledge_points WHERE id = ?", (kpid,))
    conn.commit()
    conn.close()
    return jsonify({'success': True})


# ─── Initialize database on startup ─────────────────────────────

init_db()

# ─── Entry point (local development) ───────────────────────────

if __name__ == '__main__':
    is_lan = '--lan' in sys.argv
    is_dev = '--dev' in sys.argv
    is_tunnel = '--tunnel' in sys.argv

    if is_dev:
        print("⚠️  开发调试模式 — 请勿通过 cpolar/ngrok 等隧道暴露")
        debug_mode = True
    elif is_tunnel:
        print("🔒  隧道模式 — Debug 已关闭，适合 cpolar 公网暴露")
        debug_mode = False
    elif is_lan:
        print("🔒  局域网模式 — Debug 已关闭")
        debug_mode = False
    else:
        debug_mode = False

    host = '0.0.0.0' if is_lan else '127.0.0.1'
    port = 5000

    print("=" * 50)
    print("物理题库系统已启动!")
    print(f"访问地址: http://localhost:{port}")
    print(f"管理员后台: http://localhost:{port}/admin/login")
    print(f"管理员密码: {ADMIN_PASSWORD}")
    print(f"Debug模式: {'开启 ⚠️' if debug_mode else '关闭 ✅'}")
    print("=" * 50)

    app.run(debug=debug_mode, host=host, port=port)
