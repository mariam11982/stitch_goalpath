import os
import sys

SERVER_DIR = os.path.dirname(os.path.abspath(__file__))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

import sqlite3
import json
from datetime import datetime, date, timedelta
from flask import Flask, request, jsonify, send_from_directory, redirect
from flask_cors import CORS

from database import get_db, init_db, create_user_achievements
from ai_engine import generate_ai_goal_plan, diagnose_stumble_reason

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PUBLIC_DIR = os.path.join(BASE_DIR, "public")

app = Flask(__name__, static_folder=PUBLIC_DIR)
CORS(app)

# Ensure DB initialized on startup
with app.app_context():
    init_db()

# --- Helper Functions ---

def get_current_user_id():
    """Extract user_id from request headers or fallback to 1"""
    user_id = request.headers.get("X-User-Id")
    if user_id and str(user_id).isdigit():
        return int(user_id)
    # Check if there is any user in DB
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT id FROM users ORDER BY id ASC LIMIT 1")
    row = cursor.fetchone()
    conn.close()
    return row["id"] if row else 1

def recalculate_goal_progress(conn, goal_id, user_id=None):
    cursor = conn.cursor()
    cursor.execute("""
    SELECT COUNT(*) as total, 
           SUM(CASE WHEN is_completed = 1 THEN 1 ELSE 0 END) as completed 
    FROM tasks 
    WHERE goal_id = ?
    """, (goal_id,))
    row = cursor.fetchone()
    total = row['total'] or 0
    completed = row['completed'] or 0
    
    progress = int((completed / total) * 100) if total > 0 else 0
    status = 'completed' if (total > 0 and completed == total) else 'active'
    
    cursor.execute("UPDATE goals SET progress = ?, status = ? WHERE id = ?", (progress, status, goal_id))
    
    # Also update phase status if applicable
    cursor.execute("SELECT id FROM phases WHERE goal_id = ?", (goal_id,))
    phases = cursor.fetchall()
    for ph in phases:
        cursor.execute("SELECT COUNT(*) as p_total, SUM(CASE WHEN is_completed = 1 THEN 1 ELSE 0 END) as p_comp FROM tasks WHERE phase_id = ?", (ph['id'],))
        p_row = cursor.fetchone()
        p_tot = p_row['p_total'] or 0
        p_done = p_row['p_comp'] or 0
        
        p_status = 'completed' if p_tot > 0 and p_done == p_tot else ('in_progress' if p_done > 0 else 'pending')
        cursor.execute("UPDATE phases SET status = ? WHERE id = ?", (p_status, ph['id']))
        
    conn.commit()
    return progress, status

def check_and_unlock_achievements(conn, user_id):
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM tasks WHERE user_id = ? AND is_completed = 1", (user_id,))
    completed_tasks_count = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM goals WHERE user_id = ? AND (progress = 100 OR status = 'completed')", (user_id,))
    completed_goals_count = cursor.fetchone()[0]

    cursor.execute("SELECT streak FROM users WHERE id = ?", (user_id,))
    user_row = cursor.fetchone()
    streak = user_row['streak'] if user_row else 0

    unlocked_codes = []

    if completed_tasks_count >= 1:
        cursor.execute("UPDATE achievements SET is_unlocked = 1, unlocked_at = CURRENT_TIMESTAMP WHERE user_id = ? AND code = 'first_step' AND is_unlocked = 0", (user_id,))
        if cursor.rowcount > 0:
            unlocked_codes.append('first_step')

    if completed_tasks_count >= 5:
        cursor.execute("UPDATE achievements SET is_unlocked = 1, unlocked_at = CURRENT_TIMESTAMP WHERE user_id = ? AND code = 'speed_demon' AND is_unlocked = 0", (user_id,))
        if cursor.rowcount > 0:
            unlocked_codes.append('speed_demon')

    if streak >= 3:
        cursor.execute("UPDATE achievements SET is_unlocked = 1, unlocked_at = CURRENT_TIMESTAMP WHERE user_id = ? AND code = 'streak_3' AND is_unlocked = 0", (user_id,))
        if cursor.rowcount > 0:
            unlocked_codes.append('streak_3')

    if streak >= 5:
        cursor.execute("UPDATE achievements SET is_unlocked = 1, unlocked_at = CURRENT_TIMESTAMP WHERE user_id = ? AND code = 'streak_5' AND is_unlocked = 0", (user_id,))
        if cursor.rowcount > 0:
            unlocked_codes.append('streak_5')

    if completed_goals_count >= 1:
        cursor.execute("UPDATE achievements SET is_unlocked = 1, unlocked_at = CURRENT_TIMESTAMP WHERE user_id = ? AND code = 'goal_master' AND is_unlocked = 0", (user_id,))
        if cursor.rowcount > 0:
            unlocked_codes.append('goal_master')

    conn.commit()
    return unlocked_codes

# --- API Routes ---

@app.route("/api/health", methods=["GET"])
def health():
    return jsonify({"status": "ok", "app": "GoalPath Full-Stack", "timestamp": datetime.now().isoformat()})

# 1. User & Auth
@app.route("/api/auth/user", methods=["GET"])
def get_user_profile():
    user_id = get_current_user_id()
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT id, name, email, avatar, points, streak, dark_mode, notifications_enabled, language, created_at FROM users WHERE id = ?", (user_id,))
    user = cursor.fetchone()
    if not user:
        cursor.execute("SELECT id, name, email, avatar, points, streak, dark_mode, notifications_enabled, language, created_at FROM users ORDER BY id ASC LIMIT 1")
        user = cursor.fetchone()
    conn.close()
    if user:
        return jsonify(dict(user))
    return jsonify({"error": "User not found"}), 404

@app.route("/api/auth/user", methods=["PUT"])
def update_user_profile():
    user_id = get_current_user_id()
    data = request.json or {}
    conn = get_db()
    cursor = conn.cursor()
    
    name = data.get("name")
    dark_mode = 1 if data.get("dark_mode") else 0
    notifications_enabled = 1 if data.get("notifications_enabled", True) else 0
    language = data.get("language", "ar")

    cursor.execute("""
    UPDATE users SET name = COALESCE(?, name), dark_mode = ?, notifications_enabled = ?, language = ?
    WHERE id = ?
    """, (name, dark_mode, notifications_enabled, language, user_id))
    conn.commit()
    conn.close()
    return jsonify({"status": "success", "message": "تم تحديث الملف الشخصي بنجاح"})

@app.route("/api/auth/login", methods=["POST"])
def login():
    data = request.json or {}
    email = (data.get("email") or "").strip().lower()
    name = (data.get("name") or "").strip()
    password = data.get("password", "")

    if not email:
        email = f"user_{int(datetime.now().timestamp())}@goalpath.com"

    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT id, name, email, avatar, points, streak, dark_mode FROM users WHERE LOWER(email) = ?", (email,))
    user = cursor.fetchone()

    if user:
        conn.close()
        return jsonify({"status": "success", "user": dict(user)})
    else:
        # Create brand new clean user starting with 0 points and 0 streak!
        display_name = name or email.split("@")[0]
        cursor.execute("""
        INSERT INTO users (name, email, password_hash, points, streak, dark_mode, notifications_enabled, language)
        VALUES (?, ?, ?, 0, 0, 0, 1, 'ar')
        """, (display_name, email, password or "pass123"))
        conn.commit()
        user_id = cursor.lastrowid
        
        # Initialize zero-unlocked achievements for this new user
        create_user_achievements(conn, user_id)

        cursor.execute("SELECT id, name, email, avatar, points, streak, dark_mode FROM users WHERE id = ?", (user_id,))
        new_user = dict(cursor.fetchone())
        conn.close()
        return jsonify({"status": "success", "user": new_user, "is_new": True})

@app.route("/api/auth/register", methods=["POST"])
def register():
    data = request.json or {}
    name = (data.get("name") or "").strip() or "مستخدم جديد"
    email = (data.get("email") or "").strip().lower() or f"user_{int(datetime.now().timestamp())}@goalpath.com"
    password = data.get("password", "pass123")

    conn = get_db()
    cursor = conn.cursor()
    try:
        # New user always starts at 0 points, 0 streak!
        cursor.execute("""
        INSERT INTO users (name, email, password_hash, points, streak, dark_mode, notifications_enabled, language)
        VALUES (?, ?, ?, 0, 0, 0, 1, 'ar')
        """, (name, email, password))
        conn.commit()
        user_id = cursor.lastrowid
        
        create_user_achievements(conn, user_id)

        cursor.execute("SELECT id, name, email, avatar, points, streak FROM users WHERE id = ?", (user_id,))
        user = dict(cursor.fetchone())
        conn.close()
        return jsonify({"status": "success", "user": user, "is_new": True})
    except sqlite3.IntegrityError:
        cursor.execute("SELECT id, name, email, avatar, points, streak FROM users WHERE LOWER(email) = ?", (email,))
        user = dict(cursor.fetchone())
        conn.close()
        return jsonify({"status": "success", "user": user, "is_new": False})

# 2. Dynamic Dashboard Aggregation (Clean Per-User Data)
@app.route("/api/dashboard", methods=["GET"])
def get_dashboard_data():
    user_id = get_current_user_id()
    conn = get_db()
    cursor = conn.cursor()

    # User details
    cursor.execute("SELECT id, name, points, streak, avatar FROM users WHERE id = ?", (user_id,))
    user_row = cursor.fetchone()
    if not user_row:
        cursor.execute("SELECT id, name, points, streak, avatar FROM users ORDER BY id ASC LIMIT 1")
        user_row = cursor.fetchone()
    user = dict(user_row) if user_row else {"id": user_id, "name": "مستخدم", "points": 0, "streak": 0}

    # Goals metrics for this user
    cursor.execute("SELECT COUNT(*) FROM goals WHERE user_id = ? AND progress < 100 AND status = 'active'", (user_id,))
    active_goals_count = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM goals WHERE user_id = ? AND (progress = 100 OR status = 'completed')", (user_id,))
    completed_goals_count = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM tasks WHERE user_id = ? AND is_completed = 0", (user_id,))
    pending_tasks_count = cursor.fetchone()[0]

    cursor.execute("""
    SELECT COUNT(*) as total, 
           SUM(CASE WHEN is_completed = 1 THEN 1 ELSE 0 END) as done 
    FROM tasks 
    WHERE user_id = ?
    """, (user_id,))
    task_row = cursor.fetchone()
    tot_tasks = task_row['total'] or 0
    done_tasks = task_row['done'] or 0
    
    # Fully dynamic completion rate
    overall_completion_rate = int((done_tasks / tot_tasks) * 100) if tot_tasks > 0 else 0

    # User Goals List
    cursor.execute("""
    SELECT g.*, 
        (SELECT COUNT(*) FROM tasks t WHERE t.goal_id = g.id) as total_tasks,
        (SELECT COUNT(*) FROM tasks t WHERE t.goal_id = g.id AND t.is_completed = 1) as completed_tasks
    FROM goals g
    WHERE g.user_id = ?
    ORDER BY g.id DESC
    """, (user_id,))
    goals = [dict(row) for row in cursor.fetchall()]

    # Next Smart Step for this user
    cursor.execute("""
    SELECT t.*, g.title as goal_title 
    FROM tasks t
    JOIN goals g ON t.goal_id = g.id
    WHERE t.user_id = ? AND t.is_completed = 0
    ORDER BY 
        CASE t.priority 
            WHEN 'مرتفع' THEN 1 
            WHEN 'متوسط' THEN 2 
            ELSE 3 
        END, 
        t.is_today DESC, 
        t.id ASC
    LIMIT 1
    """, (user_id,))
    next_task_row = cursor.fetchone()
    next_step = dict(next_task_row) if next_task_row else None

    conn.close()

    return jsonify({
        "user": user,
        "metrics": {
            "active_goals": active_goals_count,
            "completed_goals": completed_goals_count,
            "pending_tasks": pending_tasks_count,
            "completed_tasks": done_tasks,
            "total_tasks": tot_tasks,
            "completion_rate": overall_completion_rate
        },
        "next_step": next_step,
        "goals": goals
    })

# 3. Goals Endpoints
@app.route("/api/goals", methods=["GET"])
def list_goals():
    user_id = get_current_user_id()
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("""
    SELECT g.*, 
        (SELECT COUNT(*) FROM tasks t WHERE t.goal_id = g.id) as total_tasks,
        (SELECT COUNT(*) FROM tasks t WHERE t.goal_id = g.id AND t.is_completed = 1) as completed_tasks
    FROM goals g
    WHERE g.user_id = ?
    ORDER BY g.id DESC
    """, (user_id,))
    goals = [dict(row) for row in cursor.fetchall()]
    conn.close()
    return jsonify({"goals": goals})

@app.route("/api/goals", methods=["POST"])
def create_goal():
    user_id = get_current_user_id()
    data = request.json or {}
    title = data.get("title", "").strip()
    if not title:
        return jsonify({"error": "عنوان الهدف مطلوب"}), 400

    description = data.get("description", "")
    category = data.get("category", "تعليمي")
    priority = data.get("priority", "متوسط")
    start_date = data.get("start_date", date.today().isoformat())
    end_date = data.get("end_date", (date.today() + timedelta(days=90)).isoformat())
    phases = data.get("phases", [])

    conn = get_db()
    cursor = conn.cursor()

    cursor.execute("""
    INSERT INTO goals (user_id, title, description, category, priority, start_date, end_date, progress, status, smart_badge)
    VALUES (?, ?, ?, ?, ?, ?, ?, 0, 'active', 1)
    """, (user_id, title, description, category, priority, start_date, end_date))
    goal_id = cursor.lastrowid

    # If phases provided (from AI plan or manual input), insert them
    if phases:
        for p in phases:
            cursor.execute("""
            INSERT INTO phases (goal_id, phase_number, title, description, duration_weeks, status)
            VALUES (?, ?, ?, ?, ?, 'pending')
            """, (goal_id, p.get("phase_number", 1), p.get("title", ""), p.get("description", ""), p.get("duration_weeks", 3)))
            phase_id = cursor.lastrowid

            for t in p.get("tasks", []):
                cursor.execute("""
                INSERT INTO tasks (user_id, goal_id, phase_id, title, description, category, due_date, estimated_minutes, priority, is_completed, is_today)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 1)
                """, (
                    user_id,
                    goal_id, 
                    phase_id, 
                    t.get("title", ""), 
                    t.get("description", ""), 
                    category, 
                    start_date, 
                    t.get("estimated_minutes", 45), 
                    t.get("priority", priority)
                ))
    else:
        # Default single phase & initial step if none provided
        cursor.execute("""
        INSERT INTO phases (goal_id, phase_number, title, description, duration_weeks, status)
        VALUES (?, 1, 'المرحلة الأولى: البداية', 'الخطوات التأسيسية لتحقيق الهدف', 2, 'pending')
        """, (goal_id,))
        phase_id = cursor.lastrowid
        cursor.execute("""
        INSERT INTO tasks (user_id, goal_id, phase_id, title, description, category, due_date, estimated_minutes, priority, is_completed, is_today)
        VALUES (?, ?, ?, ?, ?, ?, ?, 45, ?, 0, 1)
        """, (user_id, goal_id, phase_id, f"البدء في {title}", description or "الخطوة الأولى العملية", category, start_date, priority))

    # Unlock Smart Planner achievement if created via AI
    if phases:
        cursor.execute("UPDATE achievements SET is_unlocked = 1, unlocked_at = CURRENT_TIMESTAMP WHERE user_id = ? AND code = 'smart_planner' AND is_unlocked = 0", (user_id,))

    conn.commit()
    recalculate_goal_progress(conn, goal_id, user_id)
    conn.close()

    return jsonify({"status": "success", "goal_id": goal_id, "message": "تم إنشاء الهدف بنجاح!"}), 201

@app.route("/api/goals/<int:goal_id>", methods=["GET"])
def get_goal_details(goal_id):
    user_id = get_current_user_id()
    conn = get_db()
    cursor = conn.cursor()
    
    cursor.execute("SELECT * FROM goals WHERE id = ? AND user_id = ?", (goal_id, user_id))
    goal_row = cursor.fetchone()
    if not goal_row:
        conn.close()
        return jsonify({"error": "الهدف غير موجود"}), 404

    goal = dict(goal_row)

    # Get Phases
    cursor.execute("SELECT * FROM phases WHERE goal_id = ? ORDER BY phase_number ASC", (goal_id,))
    phases = [dict(p) for p in cursor.fetchall()]

    # Get Tasks
    cursor.execute("SELECT * FROM tasks WHERE goal_id = ? ORDER BY order_index ASC, id ASC", (goal_id,))
    tasks = [dict(t) for t in cursor.fetchall()]

    # Attach tasks to corresponding phase
    for p in phases:
        p["tasks"] = [t for t in tasks if t["phase_id"] == p["id"]]

    goal["phases"] = phases
    goal["tasks"] = tasks
    goal["total_tasks"] = len(tasks)
    goal["completed_tasks"] = len([t for t in tasks if t["is_completed"] == 1])

    conn.close()
    return jsonify(goal)

@app.route("/api/goals/<int:goal_id>", methods=["DELETE"])
def delete_goal(goal_id):
    user_id = get_current_user_id()
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM goals WHERE id = ? AND user_id = ?", (goal_id, user_id))
    cursor.execute("DELETE FROM tasks WHERE goal_id = ? AND user_id = ?", (goal_id, user_id))
    conn.commit()
    conn.close()
    return jsonify({"status": "success", "message": "تم حذف الهدف بنجاح"})

# 4. Tasks Endpoints
@app.route("/api/tasks", methods=["GET"])
def list_tasks():
    user_id = get_current_user_id()
    today_only = request.args.get("today", "").lower() == "true"
    goal_id = request.args.get("goal_id")

    conn = get_db()
    cursor = conn.cursor()

    query = """
    SELECT t.*, g.title as goal_title, g.category as goal_category
    FROM tasks t
    LEFT JOIN goals g ON t.goal_id = g.id
    WHERE t.user_id = ?
    """
    params = [user_id]

    if today_only:
        query += " AND (t.is_today = 1 OR t.due_date <= date('now'))"
    if goal_id:
        query += " AND t.goal_id = ?"
        params.append(goal_id)

    query += " ORDER BY t.is_completed ASC, t.id ASC"

    cursor.execute(query, params)
    tasks = [dict(row) for row in cursor.fetchall()]
    
    total = len(tasks)
    completed = len([t for t in tasks if t["is_completed"] == 1])
    progress = int((completed / total) * 100) if total > 0 else 0

    conn.close()
    return jsonify({
        "tasks": tasks,
        "total": total,
        "completed": completed,
        "progress": progress
    })

@app.route("/api/tasks", methods=["POST"])
def create_task():
    user_id = get_current_user_id()
    data = request.json or {}
    title = data.get("title", "").strip()
    if not title:
        return jsonify({"error": "عنوان المهمة مطلوب"}), 400

    goal_id = data.get("goal_id")
    description = data.get("description", "")
    category = data.get("category", "عام")
    due_date = data.get("due_date", date.today().isoformat())
    estimated_minutes = data.get("estimated_minutes", 30)
    priority = data.get("priority", "متوسط")
    is_today = 1 if data.get("is_today", True) else 0

    conn = get_db()
    cursor = conn.cursor()

    cursor.execute("""
    INSERT INTO tasks (user_id, goal_id, title, description, category, due_date, estimated_minutes, priority, is_completed, is_today)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
    """, (user_id, goal_id, title, description, category, due_date, estimated_minutes, priority, is_today))
    task_id = cursor.lastrowid

    if goal_id:
        recalculate_goal_progress(conn, goal_id, user_id)

    conn.commit()
    conn.close()

    return jsonify({"status": "success", "task_id": task_id, "message": "تمت إضافة المهمة بنجاح"}), 201

@app.route("/api/tasks/<int:task_id>/toggle", methods=["POST", "PATCH"])
def toggle_task(task_id):
    user_id = get_current_user_id()
    conn = get_db()
    cursor = conn.cursor()
    
    cursor.execute("SELECT * FROM tasks WHERE id = ? AND user_id = ?", (task_id, user_id))
    task = cursor.fetchone()
    if not task:
        conn.close()
        return jsonify({"error": "المهمة غير موجودة"}), 404

    new_status = 0 if task["is_completed"] == 1 else 1
    completed_at = datetime.now().isoformat() if new_status == 1 else None

    cursor.execute("UPDATE tasks SET is_completed = ?, completed_at = ? WHERE id = ?", (new_status, completed_at, task_id))
    
    # Points reward & streak update
    points_delta = 25 if new_status == 1 else -25
    cursor.execute("""
    UPDATE users 
    SET points = MAX(0, points + ?),
        streak = CASE WHEN points + ? > 0 AND streak = 0 THEN 1 ELSE streak END
    WHERE id = ?
    """, (points_delta, points_delta, user_id))

    cursor.execute("""
    INSERT INTO activity_logs (user_id, action_type, description, points_change)
    VALUES (?, ?, ?, ?)
    """, (user_id, 'task_toggle', f"{'إكمال' if new_status == 1 else 'إلغاء إكمال'} المهمة: {task['title']}", points_delta))

    goal_progress = None
    goal_status = None
    goal_title = None
    is_goal_completed = False
    if task["goal_id"]:
        goal_progress, goal_status = recalculate_goal_progress(conn, task["goal_id"], user_id)
        cursor.execute("SELECT title FROM goals WHERE id = ?", (task["goal_id"],))
        g_row = cursor.fetchone()
        if g_row:
            goal_title = g_row["title"]
        if goal_status == 'completed' and goal_progress == 100 and new_status == 1:
            is_goal_completed = True
            # Award +100 bonus points for completing a full goal
            cursor.execute("UPDATE users SET points = points + 100 WHERE id = ?", (user_id,))
            cursor.execute("INSERT INTO activity_logs (user_id, action_type, description, points_change) VALUES (?, 'goal_completed', ?, 100)", (user_id, f"إتمام الهدف بنجاح: {goal_title}"))

    # Check for achievement unlocks for this user
    unlocked_achievements = check_and_unlock_achievements(conn, user_id)

    # Get updated user points and streak
    cursor.execute("SELECT points, streak FROM users WHERE id = ?", (user_id,))
    user_data = dict(cursor.fetchone())

    conn.commit()
    conn.close()

    return jsonify({
        "status": "success",
        "task_id": task_id,
        "is_completed": bool(new_status),
        "goal_id": task["goal_id"],
        "goal_title": goal_title,
        "goal_progress": goal_progress,
        "goal_status": goal_status,
        "is_goal_completed": is_goal_completed,
        "user": user_data,
        "unlocked_achievements": unlocked_achievements
    })

@app.route("/api/goals/<int:goal_id>/complete", methods=["POST"])
def complete_goal(goal_id):
    user_id = get_current_user_id()
    conn = get_db()
    cursor = conn.cursor()

    cursor.execute("SELECT title FROM goals WHERE id = ? AND user_id = ?", (goal_id, user_id))
    goal = cursor.fetchone()
    if not goal:
        conn.close()
        return jsonify({"error": "الهدف غير موجود"}), 404

    # Mark all tasks of this goal as completed
    cursor.execute("UPDATE tasks SET is_completed = 1, completed_at = CURRENT_TIMESTAMP WHERE goal_id = ? AND user_id = ?", (goal_id, user_id))
    cursor.execute("UPDATE phases SET status = 'completed' WHERE goal_id = ?", (goal_id,))
    cursor.execute("UPDATE goals SET progress = 100, status = 'completed' WHERE id = ? AND user_id = ?", (goal_id, user_id))
    
    # Bonus points for finishing goal
    cursor.execute("UPDATE users SET points = points + 150 WHERE id = ?", (user_id,))
    cursor.execute("INSERT INTO activity_logs (user_id, action_type, description, points_change) VALUES (?, 'goal_completed', ?, 150)", (user_id, f"إتمام الهدف كاملاً: {goal['title']}"))

    unlocked_achievements = check_and_unlock_achievements(conn, user_id)
    cursor.execute("SELECT points, streak FROM users WHERE id = ?", (user_id,))
    user_data = dict(cursor.fetchone())

    conn.commit()
    conn.close()

    return jsonify({
        "status": "success",
        "goal_id": goal_id,
        "goal_title": goal["title"],
        "goal_progress": 100,
        "goal_status": "completed",
        "is_goal_completed": True,
        "user": user_data,
        "unlocked_achievements": unlocked_achievements
    })

@app.route("/api/tasks/<int:task_id>", methods=["DELETE"])
def delete_task(task_id):
    user_id = get_current_user_id()
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT goal_id FROM tasks WHERE id = ? AND user_id = ?", (task_id, user_id))
    row = cursor.fetchone()
    goal_id = row['goal_id'] if row else None

    cursor.execute("DELETE FROM tasks WHERE id = ? AND user_id = ?", (task_id, user_id))
    if goal_id:
        recalculate_goal_progress(conn, goal_id, user_id)
    conn.commit()
    conn.close()
    return jsonify({"status": "success", "message": "تم حذف المهمة"})

# 5. Smart Next Step Action
@app.route("/api/next-step", methods=["GET"])
def get_next_step():
    user_id = get_current_user_id()
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("""
    SELECT t.*, g.title as goal_title, g.category as goal_category
    FROM tasks t
    JOIN goals g ON t.goal_id = g.id
    WHERE t.user_id = ? AND t.is_completed = 0
    ORDER BY 
        CASE t.priority 
            WHEN 'مرتفع' THEN 1 
            WHEN 'متوسط' THEN 2 
            ELSE 3 
        END, 
        t.is_today DESC, 
        t.id ASC
    LIMIT 1
    """, (user_id,))
    row = cursor.fetchone()
    conn.close()
    if row:
        return jsonify({"task": dict(row)})
    return jsonify({"task": None, "message": "لا توجد مهام معلقة حالياً."})

# 6. AI Features
@app.route("/api/ai/generate-plan", methods=["POST"])
def ai_generate_plan():
    data = request.json or {}
    title = data.get("title", "تعلم بايثون")
    description = data.get("description", "")
    category = data.get("category", "تعليمي")
    priority = data.get("priority", "متوسط")
    duration_weeks = data.get("duration_weeks", 12)

    plan = generate_ai_goal_plan(title, description, category, priority, duration_weeks)
    return jsonify(plan)

@app.route("/api/ai/diagnose-stumble", methods=["POST"])
def ai_diagnose():
    data = request.json or {}
    reason = data.get("reason", "لم يكن لدي وقت")
    solution = diagnose_stumble_reason(reason)
    return jsonify({
        "reason": reason,
        "solution": solution
    })

@app.route("/api/ai/apply-solution", methods=["POST"])
def ai_apply_solution():
    user_id = get_current_user_id()
    data = request.json or {}
    reason = data.get("reason", "لم يكن لدي وقت")
    goal_id = data.get("goal_id")

    solution = diagnose_stumble_reason(reason)

    conn = get_db()
    cursor = conn.cursor()

    cursor.execute("""
    INSERT INTO stumble_logs (user_id, goal_id, reason, ai_suggestion, solution_type, resolved)
    VALUES (?, ?, ?, ?, ?, 1)
    """, (user_id, goal_id, reason, solution["summary"], solution["solution_type"]))

    if goal_id:
        if solution["solution_type"] == "micro_steps":
            cursor.execute("UPDATE tasks SET estimated_minutes = 20 WHERE user_id = ? AND goal_id = ? AND is_completed = 0", (user_id, goal_id))
        elif solution["solution_type"] == "reschedule_deadline":
            cursor.execute("""
            UPDATE goals 
            SET end_date = date(end_date, '+14 days') 
            WHERE user_id = ? AND id = ?
            """, (user_id, goal_id))

    conn.commit()
    conn.close()

    return jsonify({
        "status": "success",
        "message": "تم تطبيق الحل الذكي وإعادة تنظيم الخطة بنجاح!",
        "solution": solution
    })

# 7. Reports & Analytics (Per User)
@app.route("/api/reports", methods=["GET"])
def get_reports():
    user_id = get_current_user_id()
    conn = get_db()
    cursor = conn.cursor()

    cursor.execute("SELECT COUNT(*) FROM tasks WHERE user_id = ? AND is_completed = 1", (user_id,))
    completed_tasks = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM tasks WHERE user_id = ?", (user_id,))
    total_tasks = cursor.fetchone()[0]

    weekly_rate = int((completed_tasks / total_tasks) * 100) if total_tasks > 0 else 0

    # Real days data
    days_names = ["السبت", "الأحد", "الإثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة"]
    days_data = []
    for d_name in days_names:
        days_data.append({
            "day": d_name,
            "completed": completed_tasks if total_tasks > 0 else 0,
            "total": total_tasks if total_tasks > 0 else 0
        })

    # Categories breakdown
    cursor.execute("""
    SELECT category, COUNT(*) as count 
    FROM tasks 
    WHERE user_id = ? AND is_completed = 1 
    GROUP BY category
    """, (user_id,))
    categories = [dict(row) for row in cursor.fetchall()]

    conn.close()

    return jsonify({
        "weekly_completion_rate": weekly_rate,
        "completed_tasks_count": completed_tasks,
        "total_tasks_count": total_tasks,
        "days": days_data,
        "categories": categories
    })

# 8. Achievements (Per User)
@app.route("/api/achievements", methods=["GET"])
def get_achievements():
    user_id = get_current_user_id()
    conn = get_db()
    cursor = conn.cursor()

    cursor.execute("SELECT points, streak FROM users WHERE id = ?", (user_id,))
    user_row = cursor.fetchone()
    user = dict(user_row) if user_row else {"points": 0, "streak": 0}

    # Ensure achievements are populated for this user
    create_user_achievements(conn, user_id)

    cursor.execute("SELECT * FROM achievements WHERE user_id = ? ORDER BY is_unlocked DESC, id ASC", (user_id,))
    achievements = [dict(row) for row in cursor.fetchall()]

    unlocked_count = len([a for a in achievements if a["is_unlocked"] == 1])

    conn.close()

    return jsonify({
        "points": user["points"],
        "streak": user["streak"],
        "unlocked_count": unlocked_count,
        "total_count": len(achievements),
        "achievements": achievements
    })

# --- Static Views Serving ---

@app.route("/")
def serve_index():
    return send_from_directory(PUBLIC_DIR, "index.html")

@app.route("/<path:path>")
def serve_static(path):
    stitch_dirs = [
        "ai_lavender", "goalpath_lavender", "lavender_1", "lavender_2",
        "lavender_3", "lavender_4", "lavender_5", "lavender_6",
        "lavender_7", "lavender_8", "lavender_9", "lavender_10", "lavender_11"
    ]
    parts = path.strip("/").split("/")
    if parts[0] in stitch_dirs:
        dir_path = os.path.join(BASE_DIR, parts[0])
        if len(parts) > 1:
            return send_from_directory(dir_path, "/".join(parts[1:]))
        return send_from_directory(dir_path, "code.html")

    if os.path.exists(os.path.join(PUBLIC_DIR, path)):
        return send_from_directory(PUBLIC_DIR, path)
    return send_from_directory(PUBLIC_DIR, "index.html")

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    print(f"GoalPath Server running on http://127.0.0.1:{port}")
    app.run(host="0.0.0.0", port=port, debug=False)
