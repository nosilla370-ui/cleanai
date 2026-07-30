import json
import os
import sqlite3
import urllib.request
from flask import Flask, jsonify, render_template, request

app = Flask(__name__)

def init_db():
    """Ensure the reviews database table exists on startup."""
    conn = sqlite3.connect("reviews.db")
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS reviews (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            platform TEXT,
            external_review_id TEXT UNIQUE,
            customer_name TEXT,
            stars INTEGER,
            review_text TEXT,
            ai_draft TEXT,
            reply_url TEXT,
            status TEXT DEFAULT 'pending'
        )
    """)
    conn.commit()
    conn.close()

# Run table creation immediately on app load
init_db()

# Reads your key securely from Render Environment Variables
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY")

# Grab credentials securely from environment variables
GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID")

import requests

GOOGLE_API_KEY = os.environ.get("GOOGLE_API_KEY")


def fetch_google_places_reviews(place_id):
    """
    Fetches up to 5 recent public Google reviews for a specific Google Place ID.
    """
    if not GOOGLE_API_KEY:
        print("Error: GOOGLE_API_KEY is not set in environment variables.")
        return []

    url = f"https://maps.googleapis.com/maps/api/place/details/json?place_id={place_id}&fields=name,rating,reviews&key={GOOGLE_API_KEY}"

    response = requests.get(url)
    data = response.json()

    if data.get("status") == "OK":
        return data.get("result", {}).get("reviews", [])
    else:
        print(f"Error fetching reviews: {data.get('status')} - {data.get('error_message')}")
        return []


def get_db():
    conn = sqlite3.connect("reviews.db")
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    """Ensure the reviews database table exists on startup."""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS reviews (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            platform TEXT,
            external_review_id TEXT UNIQUE,
            customer_name TEXT,
            stars INTEGER,
            review_text TEXT,
            ai_draft TEXT,
            reply_url TEXT,
            status TEXT DEFAULT 'pending'
        )
    """)
    conn.commit()
    conn.close()


# Initialize database table
init_db()


# --- 1. AI DRAFT GENERATOR ---
def generate_ai_draft(name, stars, text):
    if not OPENAI_API_KEY:
        # Template Fallback if API key is not configured in Render
        if stars >= 4:
            return f"Dear {name},\n\nThank you so much for the fantastic {stars}-star review! We are delighted to hear that you had a great experience with Happy Cleaners."
        elif stars == 3:
            return f"Hello {name},\n\nThank you for sharing your experience with Happy Cleaners. We appreciate your {stars}-star review and valuable feedback."
        else:
            return f"Dear {name},\n\nThank you for leaving us a review. We are truly sorry to hear that your experience did not meet your expectations."

    url = "https://api.openai.com/v1/chat/completions"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {OPENAI_API_KEY}",
    }
    prompt_content = (
        f"You are writing a customer service response for 'Happy Cleaners', a premium boutique dry cleaner.\n"
        f"Customer Name: {name}\n"
        f"Star Rating: {stars}/5\n"
        f"Customer Review: '{text if text else 'No written review provided.'}'\n\n"
        f"Write a warm, highly tailored, professional response to this customer. "
        f"Acknowledge specific details from their review if provided. Keep it concise and natural."
    )
    payload = {
        "model": "gpt-4o-mini",
        "messages": [
            {
                "role": "system",
                "content": "You are a helpful customer relations AI assistant for Happy Cleaners.",
            },
            {"role": "user", "content": prompt_content},
        ],
        "temperature": 0.7,
    }
    try:
        req = urllib.request.Request(
            url, data=json.dumps(payload).encode("utf-8"), headers=headers
        )
        with urllib.request.urlopen(req, timeout=12) as res:
            data = json.loads(res.read().decode("utf-8"))
            return data["choices"][0]["message"]["content"].strip()
    except Exception as e:
        print("OpenAI API Error:", e)
        return f"Thanks for your feedback, {name}! We appreciate your support."


# --- 2. RECEIVE NEW REVIEW / DIRECT GENERATION ---
@app.route("/api/ingest", methods=["POST"])
def ingest_review():
    data = request.json or {}
    customer_name = data.get("customer_name", "Customer")
    stars = int(data.get("stars", 5))
    review_text = data.get("review_text", "")

    ai_response = generate_ai_draft(customer_name, stars, review_text)

    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        """
        INSERT OR IGNORE INTO reviews 
        (platform, external_review_id, customer_name, stars, review_text, ai_draft, reply_url)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    """,
        (
            data.get("platform", "direct"),
            data.get("external_review_id", f"manual_{os.urandom(4).hex()}"),
            customer_name,
            stars,
            review_text,
            ai_response,
            data.get("reply_url", "https://biz.yelp.com"),
        ),
    )
    conn.commit()
    conn.close()
    return jsonify({"status": "success", "ai_draft": ai_response})


# --- 3. FETCH PENDING REVIEWS ---
@app.route("/api/pending", methods=["GET"])
def get_pending():
    try:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM reviews WHERE status = 'pending'")
        reviews = [dict(row) for row in cursor.fetchall()]
        conn.close()
        return jsonify(reviews)
    except sqlite3.OperationalError as e:
        # If table doesn't exist yet or DB issue occurs
        print("Database query error:", e)
        return jsonify([])


# --- 4. APPROVAL ACTION ---
@app.route("/api/approve/<int:review_id>", methods=["POST"])
def approve_review(review_id):
    data = request.json or {}
    final_text = data.get("final_text")

    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM reviews WHERE id = ?", (review_id,))
    review = cursor.fetchone()

    if not review:
        conn.close()
        return jsonify({"error": "Review not found"}), 404

    if review["platform"] == "google":
        post_to_google(review["external_review_id"], final_text)

    cursor.execute(
        "UPDATE reviews SET status = 'approved', ai_draft = ? WHERE id = ?",
        (final_text, review_id),
    )
    conn.commit()
    conn.close()

    return jsonify(
        {
            "status": "success",
            "platform": review["platform"],
            "reply_url": review["reply_url"],
        }
    )


def post_to_google(review_id, reply_text):
    """Sends reply directly to Google Business Profile API."""
    url = f"https://mybusiness.googleapis.com/v4/{review_id}/reply"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {GOOGLE_OAUTH_TOKEN}",
    }
    payload = {"comment": reply_text}
    try:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="PUT",
        )
        with urllib.request.urlopen(req, timeout=10) as res:
            return res.status == 200
    except Exception as e:
        print("Google API Error:", e)
        return False


# --- 5. MAIN DASHBOARD ROUTE ---
@app.route("/")
def dashboard():
    return render_template("dashboard.html")


if __name__ == "__main__":
    app.run(debug=True)