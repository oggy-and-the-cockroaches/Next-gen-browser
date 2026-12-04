from quart import Quart, request, jsonify, render_template, Response, session, send_from_directory
import aiohttp
from werkzeug.security import generate_password_hash, check_password_hash
from bs4 import BeautifulSoup
from urllib.parse import urljoin, quote, urlparse
import asyncio
import os
import sqlite3
import logging
import re
from dotenv import load_dotenv
from cryptography.fernet import Fernet

try:
    import aiomysql
except ImportError:
    aiomysql = None

# Load environment variables
load_dotenv()

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = Quart(__name__, template_folder='templates', static_folder='static')
app.secret_key = os.getenv("SECRET_KEY", "dev-secret-key-change-in-prod")


# === CONFIGURATION ===
class Config:
    DB_HOST = os.getenv("DB_HOST", "localhost")
    DB_PORT = int(os.getenv("DB_PORT", 3306))
    DB_USER = os.getenv("DB_USER", "root")
    DB_PASSWORD = os.getenv("DB_PASSWORD", "")
    DB_NAME = os.getenv("DB_NAME", "browser_db")
    DB_ENGINE = os.getenv("DB_ENGINE", "auto")  # auto | mysql | sqlite
    SQLITE_PATH = os.getenv(
        "SQLITE_PATH",
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "browser_data.db"),
    )
    API_KEY = os.getenv("API_KEY")
    CSE_ID = os.getenv("CSE_ID")
    PORT = int(os.getenv("PORT", 5000))


def _load_or_create_encryption_key():
    """Load Fernet key from env or local keyfile so restarts don't lose saved passwords."""
    env_key = os.getenv("ENCRYPTION_KEY")
    if env_key:
        return env_key.strip()

    key_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".encryption_key")
    if os.path.exists(key_file):
        try:
            with open(key_file, "r", encoding="utf-8") as f:
                saved = f.read().strip()
                if saved:
                    return saved
        except Exception as e:
            logger.warning(f"Could not read key file: {e}")

    new_key = Fernet.generate_key().decode()
    try:
        with open(key_file, "w", encoding="utf-8") as f:
            f.write(new_key)
        logger.info("Generated and persisted local .encryption_key for password vault.")
    except Exception as e:
        logger.warning(f"Could not persist encryption key: {e}")
    return new_key


ENCRYPTION_KEY = _load_or_create_encryption_key()
cipher_suite = Fernet(ENCRYPTION_KEY.encode())


# === DATABASE MANAGER (MySQL + Automatic SQLite Fallback) ===
class DatabaseManager:
    def __init__(self):
        self.pool = None
        self.backend = None  # "mysql" or "sqlite"
        self._sqlite_lock = asyncio.Lock()

    async def init_pool(self):
        """Initialize MySQL pool if available, otherwise seamlessly fall back to SQLite."""
        if Config.DB_ENGINE != "sqlite" and aiomysql is not None:
            max_retries = 2
            for attempt in range(max_retries):
                try:
                    await self._ensure_mysql_database_exists()
                    self.pool = await aiomysql.create_pool(
                        host=Config.DB_HOST,
                        port=Config.DB_PORT,
                        user=Config.DB_USER,
                        password=Config.DB_PASSWORD,
                        db=Config.DB_NAME,
                        autocommit=True,
                        minsize=1,
                        maxsize=10,
                        pool_recycle=3600,
                        echo=False,
                    )
                    self.backend = "mysql"
                    logger.info(f"Connected to MySQL at {Config.DB_HOST}:{Config.DB_NAME}")
                    await self._init_tables()
                    return
                except Exception as e:
                    logger.warning(f"MySQL unavailable (attempt {attempt + 1}/{max_retries}): {e}")
                    if attempt < max_retries - 1:
                        await asyncio.sleep(1)

        # Fallback to SQLite
        self.pool = None
        self.backend = "sqlite"
        logger.info(f"Using built-in SQLite database at {Config.SQLITE_PATH}")
        await self._init_tables()

    async def _ensure_mysql_database_exists(self):
        conn = await aiomysql.connect(
            host=Config.DB_HOST,
            port=Config.DB_PORT,
            user=Config.DB_USER,
            password=Config.DB_PASSWORD,
            connect_timeout=3,
        )
        async with conn.cursor() as cur:
            await cur.execute(f"CREATE DATABASE IF NOT EXISTS `{Config.DB_NAME}`")
        conn.close()

    def _sqlite_exec_sync(self, query, args=(), fetch=None):
        sqlite_query = query.replace("%s", "?")
        with sqlite3.connect(Config.SQLITE_PATH) as conn:
            conn.execute("PRAGMA foreign_keys = ON")
            cur = conn.cursor()
            cur.execute(sqlite_query, args)
            if fetch == "one":
                result = cur.fetchone()
            elif fetch == "all":
                result = cur.fetchall()
            else:
                result = cur.lastrowid
            conn.commit()
            return result

    async def _init_tables(self):
        if self.backend == "mysql":
            await self._init_mysql_tables()
        else:
            await self._init_sqlite_tables()

    async def _init_sqlite_tables(self):
        statements = [
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                phone TEXT UNIQUE NOT NULL,
                username TEXT NOT NULL,
                password TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                last_login TIMESTAMP NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT,
                type TEXT NOT NULL,
                query_or_url TEXT,
                timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS saved_passwords (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT,
                site_url TEXT NOT NULL,
                site_name TEXT,
                login_username TEXT NOT NULL,
                encrypted_password TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                UNIQUE (user_id, site_url, login_username)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS autofill_data (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT,
                field_name TEXT NOT NULL,
                field_value TEXT NOT NULL,
                field_type TEXT DEFAULT 'text',
                use_count INTEGER DEFAULT 1,
                last_used TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                UNIQUE (user_id, field_name, field_value)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS downloads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT,
                filename TEXT NOT NULL,
                file_path TEXT NOT NULL,
                file_size INTEGER,
                mime_type TEXT,
                source_url TEXT,
                download_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS extensions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                description TEXT,
                code TEXT NOT NULL,
                enabled INTEGER DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS bookmarks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                url TEXT NOT NULL,
                favicon TEXT DEFAULT '',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                UNIQUE (user_id, url)
            )
            """,
        ]
        async with self._sqlite_lock:
            for stmt in statements:
                await asyncio.to_thread(self._sqlite_exec_sync, stmt)
        logger.info("SQLite tables initialized successfully")

    async def _init_mysql_tables(self):
        if not self.pool:
            return
        async with self.pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute("""
                    CREATE TABLE IF NOT EXISTS users (
                        id INT AUTO_INCREMENT PRIMARY KEY,
                        phone VARCHAR(20) UNIQUE NOT NULL,
                        username VARCHAR(50) NOT NULL,
                        password VARCHAR(255) NOT NULL,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        last_login TIMESTAMP NULL,
                        INDEX idx_phone (phone)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """)
                await cur.execute("""
                    CREATE TABLE IF NOT EXISTS history (
                        id INT AUTO_INCREMENT PRIMARY KEY,
                        user_id INT NOT NULL,
                        username VARCHAR(50),
                        type VARCHAR(10) NOT NULL,
                        query_or_url TEXT,
                        timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                        INDEX idx_user_timestamp (user_id, timestamp),
                        INDEX idx_type (type)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """)
                await cur.execute("""
                    CREATE TABLE IF NOT EXISTS saved_passwords (
                        id INT AUTO_INCREMENT PRIMARY KEY,
                        user_id INT NOT NULL,
                        username VARCHAR(50),
                        site_url VARCHAR(500) NOT NULL,
                        site_name VARCHAR(200),
                        login_username VARCHAR(200) NOT NULL,
                        encrypted_password TEXT NOT NULL,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                        UNIQUE KEY unique_site_user (user_id, site_url(255), login_username(100)),
                        INDEX idx_user_site (user_id, site_url(255))
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """)
                await cur.execute("""
                    CREATE TABLE IF NOT EXISTS autofill_data (
                        id INT AUTO_INCREMENT PRIMARY KEY,
                        user_id INT NOT NULL,
                        username VARCHAR(50),
                        field_name VARCHAR(100) NOT NULL,
                        field_value TEXT NOT NULL,
                        field_type VARCHAR(50) DEFAULT 'text',
                        use_count INT DEFAULT 1,
                        last_used TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                        UNIQUE KEY unique_field (user_id, field_name, field_value(255)),
                        INDEX idx_user_field (user_id, field_name)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """)
                await cur.execute("""
                    CREATE TABLE IF NOT EXISTS downloads (
                        id INT AUTO_INCREMENT PRIMARY KEY,
                        user_id INT NOT NULL,
                        username VARCHAR(50),
                        filename VARCHAR(500) NOT NULL,
                        file_path TEXT NOT NULL,
                        file_size BIGINT,
                        mime_type VARCHAR(200),
                        source_url TEXT,
                        download_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                        INDEX idx_user_date (user_id, download_date)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """)
                await cur.execute("""
                    CREATE TABLE IF NOT EXISTS extensions (
                        id INT AUTO_INCREMENT PRIMARY KEY,
                        user_id INT NOT NULL,
                        name VARCHAR(100) NOT NULL,
                        description TEXT,
                        code TEXT NOT NULL,
                        enabled BOOLEAN DEFAULT TRUE,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """)
                await cur.execute("""
                    CREATE TABLE IF NOT EXISTS bookmarks (
                        id INT AUTO_INCREMENT PRIMARY KEY,
                        user_id INT NOT NULL,
                        title VARCHAR(255) NOT NULL,
                        url VARCHAR(500) NOT NULL,
                        favicon VARCHAR(500) DEFAULT '',
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                        UNIQUE KEY unique_user_bookmark (user_id, url(255))
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """)
        logger.info("MySQL tables initialized successfully")

    async def close(self):
        if self.pool:
            self.pool.close()
            await self.pool.wait_closed()
            logger.info("Database pool closed.")

    async def execute(self, query, args=()):
        if self.backend == "sqlite":
            try:
                async with self._sqlite_lock:
                    return await asyncio.to_thread(self._sqlite_exec_sync, query, args)
            except Exception as e:
                logger.error(f"SQLite Execute Error: {e}")
                return None

        if not self.pool:
            return None
        try:
            async with self.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(query, args)
                    return cur.lastrowid
        except Exception as e:
            logger.error(f"DB Execute Error: {e}")
            return None

    async def fetch_one(self, query, args=()):
        if self.backend == "sqlite":
            try:
                async with self._sqlite_lock:
                    return await asyncio.to_thread(self._sqlite_exec_sync, query, args, "one")
            except Exception as e:
                logger.error(f"SQLite Fetch Error: {e}")
                return None

        if not self.pool:
            return None
        try:
            async with self.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(query, args)
                    return await cur.fetchone()
        except Exception as e:
            logger.error(f"DB Fetch Error: {e}")
            return None

    async def fetch_all(self, query, args=()):
        if self.backend == "sqlite":
            try:
                async with self._sqlite_lock:
                    return await asyncio.to_thread(self._sqlite_exec_sync, query, args, "all")
            except Exception as e:
                logger.error(f"SQLite Fetch All Error: {e}")
                return []

        if not self.pool:
            return []
        try:
            async with self.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(query, args)
                    return await cur.fetchall()
        except Exception as e:
            logger.error(f"DB Fetch All Error: {e}")
            return []


db = DatabaseManager()

# === CACHE ===
SEARCH_CACHE = {}
PAGE_CACHE = {}


def _format_ts(val):
    if val is None:
        return None
    if hasattr(val, "isoformat"):
        return val.isoformat()
    return str(val)


# === LIFECYCLE HOOKS ===
@app.before_serving
async def startup():
    await db.init_pool()


@app.after_serving
async def shutdown():
    await db.close()


@app.after_request
def add_cors_headers(response):
    origin = request.headers.get("Origin")
    if origin and (
        origin.startswith("http://127.0.0.1")
        or origin.startswith("http://localhost")
        or origin == "null"
    ):
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Credentials"] = "true"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, DELETE, OPTIONS"

    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


# === HELPER FUNCTIONS ===
def is_safe_public_url(url: str) -> bool:
    """Validate that URL is http/https and not targeting local/private proxy loops."""
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return False
        host = (parsed.hostname or "").lower()
        if not host:
            return False
        if host in ("localhost", "127.0.0.1", "0.0.0.0", "::1"):
            return False
        return True
    except Exception:
        return False


async def fetch_url_content(url):
    """Fetches URL content with proper headers and error handling."""
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        )
    }
    try:
        timeout = aiohttp.ClientTimeout(total=15)
        async with aiohttp.ClientSession(timeout=timeout) as http_session:
            async with http_session.get(url, headers=headers) as resp:
                content = await resp.read()
                return content, resp.headers.get("Content-Type", "")
    except Exception as e:
        logger.error(f"Fetch error for {url}: {e}")
        return None, None


async def fallback_web_search(query, num_results=8):
    """Fallback search using DuckDuckGo Instant Answer + Wikipedia OpenSearch, then curated demo data."""
    results = []
    timeout = aiohttp.ClientTimeout(total=6)
    headers = {"User-Agent": "NextGenBrowser/1.0"}

    try:
        async with aiohttp.ClientSession(timeout=timeout) as http_session:
            # 1. DuckDuckGo Instant Answer API
            try:
                async with http_session.get(
                    "https://api.duckduckgo.com/",
                    params={"q": query, "format": "json", "no_html": "1", "skip_disambig": "1"},
                    headers=headers,
                ) as resp:
                    if resp.status == 200:
                        data = await resp.json(content_type=None)
                        if data.get("AbstractURL") and data.get("AbstractText"):
                            domain = urlparse(data["AbstractURL"]).netloc
                            results.append({
                                "title": data.get("Heading") or query,
                                "url": data["AbstractURL"],
                                "snippet": data["AbstractText"][:260],
                                "icon": f"https://{domain}/favicon.ico" if domain else "",
                            })
                        for topic in data.get("RelatedTopics", []):
                            if isinstance(topic, dict) and topic.get("FirstURL") and topic.get("Text"):
                                url = topic["FirstURL"]
                                domain = urlparse(url).netloc
                                results.append({
                                    "title": topic["Text"].split(" - ")[0][:80],
                                    "url": url,
                                    "snippet": topic["Text"][:220],
                                    "icon": f"https://{domain}/favicon.ico" if domain else "",
                                })
                                if len(results) >= num_results:
                                    break
            except Exception as e:
                logger.debug(f"DuckDuckGo fallback error: {e}")

            # 2. Wikipedia OpenSearch API if still sparse
            if len(results) < 4:
                try:
                    async with http_session.get(
                        "https://en.wikipedia.org/w/api.php",
                        params={
                            "action": "opensearch",
                            "search": query,
                            "limit": num_results - len(results),
                            "namespace": 0,
                            "format": "json",
                        },
                        headers=headers,
                    ) as resp:
                        if resp.status == 200:
                            wiki = await resp.json(content_type=None)
                            if isinstance(wiki, list) and len(wiki) >= 4:
                                titles, descs, urls = wiki[1], wiki[2], wiki[3]
                                for t, d, u in zip(titles, descs, urls):
                                    if not any(r["url"] == u for r in results):
                                        results.append({
                                            "title": f"{t} - Wikipedia",
                                            "url": u,
                                            "snippet": d or f"Wikipedia article on {t}.",
                                            "icon": "https://en.wikipedia.org/favicon.ico",
                                        })
                except Exception as e:
                    logger.debug(f"Wikipedia fallback error: {e}")
    except Exception:
        pass

    # 3. Offline / guaranteed curated results so search never returns an empty dead end
    if not results:
        q_enc = quote(query)
        results = [
            {
                "title": f"{query} — Wikipedia",
                "url": f"https://en.wikipedia.org/wiki/Special:Search?search={q_enc}",
                "snippet": f"Explore encyclopedic articles, references, and summaries related to \"{query}\".",
                "icon": "https://en.wikipedia.org/favicon.ico",
            },
            {
                "title": f"{query} — MDN Web Docs",
                "url": f"https://developer.mozilla.org/en-US/search?q={q_enc}",
                "snippet": f"Documentation, guides, and technical references matching \"{query}\".",
                "icon": "https://developer.mozilla.org/favicon.ico",
            },
            {
                "title": f"{query} — GitHub Repositories",
                "url": f"https://github.com/search?q={q_enc}",
                "snippet": f"Open-source projects, code examples, and discussions for \"{query}\".",
                "icon": "https://github.com/favicon.ico",
            },
            {
                "title": f"{query} — DuckDuckGo Search",
                "url": f"https://duckduckgo.com/?q={q_enc}",
                "snippet": f"Privacy-first web search results for \"{query}\".",
                "icon": "https://duckduckgo.com/favicon.ico",
            },
        ]

    return results[:num_results]


async def google_search(query, num_results=8):
    if query in SEARCH_CACHE:
        return SEARCH_CACHE[query]

    if not Config.API_KEY or not Config.CSE_ID:
        results = await fallback_web_search(query, num_results)
        SEARCH_CACHE[query] = results
        return results

    url = "https://www.googleapis.com/customsearch/v1"
    params = {
        "q": query,
        "key": Config.API_KEY,
        "cx": Config.CSE_ID,
        "num": num_results,
    }

    try:
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout) as http_session:
            async with http_session.get(url, params=params) as response:
                if response.status != 200:
                    logger.warning(f"Google Search API returned {response.status}, using fallback")
                    results = await fallback_web_search(query, num_results)
                    SEARCH_CACHE[query] = results
                    return results
                data = await response.json()
    except Exception as e:
        logger.error(f"Search API error: {e}")
        return await fallback_web_search(query, num_results)

    results = []
    for item in data.get("items", []):
        website = item.get("link")
        if not website:
            continue
        try:
            domain = urlparse(website).netloc
            favicon = f"https://{domain}/favicon.ico"
        except Exception:
            favicon = ""
        results.append({
            "title": item.get("title", website),
            "url": website,
            "snippet": item.get("snippet", ""),
            "icon": favicon,
        })

    if not results:
        results = await fallback_web_search(query, num_results)

    SEARCH_CACHE[query] = results
    return results


# === ROUTES ===

@app.route("/")
async def index():
    if "user_id" not in session:
        return await render_template("login.html")
    return await render_template("index.html")


@app.route("/login", methods=["GET"])
async def login_page():
    return await render_template("login.html")


@app.route("/api/health", methods=["GET"])
async def health():
    return jsonify({
        "status": "ok",
        "db_backend": db.backend,
        "authenticated": "user_id" in session,
    })


@app.route("/api/register", methods=["POST"])
async def register():
    data = await request.get_json() or {}
    phone = (data.get("phone") or "").strip()
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""

    if not all([phone, username, password]):
        return jsonify({"error": "Missing fields"}), 400

    existing = await db.fetch_one("SELECT id FROM users WHERE phone = %s", (phone,))
    if existing:
        return jsonify({"error": "User already exists"}), 409

    hashed_pw = generate_password_hash(password)
    await db.execute(
        "INSERT INTO users (phone, username, password) VALUES (%s, %s, %s)",
        (phone, username, hashed_pw),
    )
    return jsonify({"message": "User created"}), 201


@app.route("/api/login", methods=["POST"])
async def login():
    data = await request.get_json() or {}
    phone = (data.get("phone") or "").strip()
    password = data.get("password") or ""

    if not phone or not password:
        return jsonify({"error": "Missing credentials"}), 400

    user = await db.fetch_one("SELECT id, password, username FROM users WHERE phone = %s", (phone,))
    if user and check_password_hash(user[1], password):
        session["user_id"] = user[0]
        session["phone"] = phone
        session["username"] = user[2]
        if data.get("remember"):
            session.permanent = True

        await db.execute("UPDATE users SET last_login = CURRENT_TIMESTAMP WHERE id = %s", (user[0],))
        logger.info(f"User {user[2]} logged in successfully")
        return jsonify({"message": "Logged in", "username": user[2]})

    logger.warning(f"Failed login attempt for phone: {phone}")
    return jsonify({"error": "Invalid credentials"}), 401


@app.route("/api/guest", methods=["POST"])
async def guest_login():
    """Instant demo/guest login without requiring registration."""
    guest_phone = "guest-demo"
    user = await db.fetch_one("SELECT id, username FROM users WHERE phone = %s", (guest_phone,))
    if not user:
        hashed = generate_password_hash("guest-demo-session")
        await db.execute(
            "INSERT INTO users (phone, username, password) VALUES (%s, %s, %s)",
            (guest_phone, "Guest Explorer", hashed),
        )
        user = await db.fetch_one("SELECT id, username FROM users WHERE phone = %s", (guest_phone,))

    if not user:
        return jsonify({"error": "Failed to initialize guest session"}), 500

    session["user_id"] = user[0]
    session["phone"] = guest_phone
    session["username"] = user[1]
    return jsonify({"message": "Logged in as Guest", "username": user[1]})


@app.route("/api/logout")
async def logout():
    session.clear()
    return jsonify({"message": "Logged out"})


@app.route("/api/user")
async def get_user():
    if "user_id" in session:
        return jsonify({"phone": session.get("phone"), "username": session.get("username")})
    return jsonify(None), 401


@app.route("/api/search")
async def search():
    query = request.args.get("q", "").strip()
    incognito = request.args.get("incognito", "false") == "true"

    if not query:
        return jsonify([])

    if not incognito and "user_id" in session:
        await db.execute(
            "INSERT INTO history (user_id, username, type, query_or_url) VALUES (%s, %s, 'search', %s)",
            (session["user_id"], session.get("username"), query),
        )

    return jsonify(await google_search(query))


@app.route("/view")
async def view():
    url = request.args.get("url", "").strip()
    incognito = request.args.get("incognito", "false") == "true"

    if not url or not is_safe_public_url(url):
        return (
            "<html><body style='background:#0b0c12;color:#f1f5f9;font-family:sans-serif;padding:40px;'>"
            "<h2>Blocked or Invalid URL</h2><p>Only valid public http:// or https:// URLs can be loaded.</p>"
            "</body></html>",
            400,
        )

    if not incognito and "user_id" in session:
        await db.execute(
            "INSERT INTO history (user_id, username, type, query_or_url) VALUES (%s, %s, 'visit', %s)",
            (session["user_id"], session.get("username"), url),
        )

    if url in PAGE_CACHE:
        content, c_type = PAGE_CACHE[url]
        return Response(content, content_type=c_type)

    content, content_type = await fetch_url_content(url)
    if not content:
        return (
            f"<html><body style='background:#0b0c12;color:#f1f5f9;font-family:sans-serif;padding:40px;'>"
            f"<h2>Unable to Reach Page</h2><p>Could not fetch <code>{url}</code>.</p>"
            f"</body></html>",
            502,
        )

    if content_type and "text/html" in content_type:
        try:
            soup = BeautifulSoup(content, "lxml")
            skip_prefixes = ("#", "javascript:", "mailto:", "tel:", "data:", "blob:")
            for tag in soup.find_all(["a", "link", "script", "img", "iframe", "form"]):
                attr = "href" if tag.name in ["a", "link"] else "action" if tag.name == "form" else "src"
                if tag.has_attr(attr):
                    val = (tag[attr] or "").strip()
                    if not val or val.lower().startswith(skip_prefixes):
                        continue
                    abs_url = urljoin(url, val)
                    if not abs_url.startswith(("http://", "https://")):
                        continue
                    proxy_url = f"/view?url={quote(abs_url, safe='')}"
                    if incognito:
                        proxy_url += "&incognito=true"
                    tag[attr] = proxy_url

            html_out = str(soup)
            PAGE_CACHE[url] = (html_out, "text/html")
            return Response(html_out, content_type="text/html")
        except Exception as e:
            logger.error(f"Parsing error: {e}")
            return Response(content, content_type=content_type)

    return Response(content, content_type=content_type)


# === BOOKMARKS ROUTES ===

@app.route("/api/bookmarks", methods=["GET"])
async def get_bookmarks():
    if "user_id" not in session:
        return jsonify({"error": "Not authenticated"}), 401

    rows = await db.fetch_all(
        "SELECT id, title, url, favicon, created_at FROM bookmarks WHERE user_id = %s ORDER BY created_at DESC",
        (session["user_id"],),
    )
    return jsonify([
        {
            "id": r[0],
            "title": r[1],
            "url": r[2],
            "favicon": r[3] or "",
            "created_at": _format_ts(r[4]),
        }
        for r in rows
    ])


@app.route("/api/bookmarks", methods=["POST"])
async def add_bookmark():
    if "user_id" not in session:
        return jsonify({"error": "Not authenticated"}), 401

    data = await request.get_json() or {}
    title = (data.get("title") or "").strip()
    url = (data.get("url") or "").strip()
    favicon = (data.get("favicon") or "").strip()

    if not url:
        return jsonify({"error": "URL is required"}), 400
    if not title:
        title = url

    existing = await db.fetch_one(
        "SELECT id FROM bookmarks WHERE user_id = %s AND url = %s",
        (session["user_id"], url),
    )
    if existing:
        await db.execute(
            "UPDATE bookmarks SET title = %s, favicon = %s WHERE id = %s AND user_id = %s",
            (title, favicon, existing[0], session["user_id"]),
        )
        return jsonify({"id": existing[0], "message": "Bookmark updated"}), 200

    new_id = await db.execute(
        "INSERT INTO bookmarks (user_id, title, url, favicon) VALUES (%s, %s, %s, %s)",
        (session["user_id"], title, url, favicon),
    )
    return jsonify({"id": new_id, "message": "Bookmark added"}), 201


@app.route("/api/bookmarks/<int:bookmark_id>", methods=["DELETE"])
async def delete_bookmark(bookmark_id):
    if "user_id" not in session:
        return jsonify({"error": "Not authenticated"}), 401

    await db.execute(
        "DELETE FROM bookmarks WHERE id = %s AND user_id = %s",
        (bookmark_id, session["user_id"]),
    )
    return jsonify({"message": "Bookmark deleted"}), 200


# === PASSWORD MANAGER ROUTES ===

@app.route("/api/passwords", methods=["GET"])
async def get_passwords():
    if "user_id" not in session:
        return jsonify({"error": "Not authenticated"}), 401

    rows = await db.fetch_all(
        """
        SELECT id, site_url, site_name, login_username, created_at, updated_at
        FROM saved_passwords
        WHERE user_id = %s
        ORDER BY updated_at DESC
        """,
        (session["user_id"],),
    )
    return jsonify([
        {
            "id": row[0],
            "site_url": row[1],
            "site_name": row[2],
            "login_username": row[3],
            "created_at": _format_ts(row[4]),
            "updated_at": _format_ts(row[5]),
        }
        for row in rows
    ])


@app.route("/api/passwords/<int:password_id>", methods=["GET"])
async def get_password(password_id):
    if "user_id" not in session:
        return jsonify({"error": "Not authenticated"}), 401

    row = await db.fetch_one(
        "SELECT encrypted_password FROM saved_passwords WHERE id = %s AND user_id = %s",
        (password_id, session["user_id"]),
    )
    if not row:
        return jsonify({"error": "Password not found"}), 404

    encrypted_data = row[0]
    try:
        decrypted = cipher_suite.decrypt(encrypted_data.encode()).decode()
    except Exception:
        try:
            import base64
            decrypted = base64.b64decode(encrypted_data).decode("utf-8")
            new_encrypted = cipher_suite.encrypt(decrypted.encode()).decode()
            await db.execute(
                "UPDATE saved_passwords SET encrypted_password = %s WHERE id = %s",
                (new_encrypted, password_id),
            )
        except Exception as e:
            logger.error(f"Failed to decrypt password {password_id}: {e}")
            return jsonify({"error": "Failed to decrypt password"}), 500

    return jsonify({"password": decrypted})


@app.route("/api/passwords", methods=["POST"])
async def save_password():
    if "user_id" not in session:
        return jsonify({"error": "Not authenticated"}), 401

    data = await request.get_json() or {}
    site_url = data.get("site_url")
    site_name = data.get("site_name")
    login_username = data.get("login_username")
    password = data.get("password")

    if not all([site_url, login_username, password]):
        return jsonify({"error": "Missing required fields"}), 400

    encrypted = cipher_suite.encrypt(password.encode()).decode()
    existing = await db.fetch_one(
        "SELECT id FROM saved_passwords WHERE user_id = %s AND site_url = %s AND login_username = %s",
        (session["user_id"], site_url, login_username),
    )
    if existing:
        await db.execute(
            """
            UPDATE saved_passwords
            SET encrypted_password = %s, site_name = %s, updated_at = CURRENT_TIMESTAMP
            WHERE id = %s
            """,
            (encrypted, site_name, existing[0]),
        )
    else:
        await db.execute(
            """
            INSERT INTO saved_passwords (user_id, username, site_url, site_name, login_username, encrypted_password)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (session["user_id"], session.get("username"), site_url, site_name, login_username, encrypted),
        )
    return jsonify({"message": "Password saved successfully"}), 200


@app.route("/api/passwords/<int:password_id>", methods=["DELETE"])
async def delete_password(password_id):
    if "user_id" not in session:
        return jsonify({"error": "Not authenticated"}), 401

    await db.execute(
        "DELETE FROM saved_passwords WHERE id = %s AND user_id = %s",
        (password_id, session["user_id"]),
    )
    return jsonify({"message": "Password deleted"}), 200


@app.route("/api/passwords/search", methods=["GET"])
async def search_passwords():
    if "user_id" not in session:
        return jsonify({"error": "Not authenticated"}), 401

    url = request.args.get("url", "")
    if not url:
        return jsonify([])

    parsed = urlparse(url)
    domain = parsed.netloc or parsed.path
    rows = await db.fetch_all(
        """
        SELECT id, site_url, site_name, login_username
        FROM saved_passwords
        WHERE user_id = %s AND site_url LIKE %s
        ORDER BY updated_at DESC
        """,
        (session["user_id"], f"%{domain}%"),
    )
    return jsonify([
        {"id": r[0], "site_url": r[1], "site_name": r[2], "login_username": r[3]}
        for r in rows
    ])


# === AUTOFILL ROUTES ===

@app.route("/api/autofill", methods=["GET"])
async def get_autofill_suggestions():
    if "user_id" not in session:
        return jsonify([])

    field_name = request.args.get("field_name", "")
    field_type = request.args.get("field_type", "")
    if not field_name:
        return jsonify([])

    if field_type:
        rows = await db.fetch_all(
            """
            SELECT field_value, use_count FROM autofill_data
            WHERE user_id = %s AND field_name = %s AND field_type = %s
            ORDER BY use_count DESC, last_used DESC LIMIT 5
            """,
            (session["user_id"], field_name, field_type),
        )
    else:
        rows = await db.fetch_all(
            """
            SELECT field_value, use_count FROM autofill_data
            WHERE user_id = %s AND field_name = %s
            ORDER BY use_count DESC, last_used DESC LIMIT 5
            """,
            (session["user_id"], field_name),
        )

    return jsonify([{"value": row[0], "count": row[1]} for row in rows])


@app.route("/api/autofill", methods=["POST"])
async def save_autofill_data():
    if "user_id" not in session:
        return jsonify({"error": "Not authenticated"}), 401

    data = await request.get_json() or {}
    form_data = data.get("form_data", [])
    if not form_data:
        return jsonify({"error": "No data provided"}), 400

    for field in form_data:
        field_name = field.get("name")
        field_value = field.get("value")
        field_type = field.get("type", "text")
        if not field_name or not field_value or field_type == "password":
            continue

        existing = await db.fetch_one(
            "SELECT id FROM autofill_data WHERE user_id = %s AND field_name = %s AND field_value = %s",
            (session["user_id"], field_name, field_value),
        )
        if existing:
            await db.execute(
                "UPDATE autofill_data SET use_count = use_count + 1, last_used = CURRENT_TIMESTAMP WHERE id = %s",
                (existing[0],),
            )
        else:
            await db.execute(
                """
                INSERT INTO autofill_data (user_id, username, field_name, field_value, field_type, use_count)
                VALUES (%s, %s, %s, %s, %s, 1)
                """,
                (session["user_id"], session.get("username"), field_name, field_value, field_type),
            )

    return jsonify({"message": "Autofill data saved"}), 200


# === HISTORY ROUTES ===

@app.route("/api/history", methods=["GET"])
async def get_history():
    if "user_id" not in session:
        return jsonify({"error": "Not authenticated"}), 401

    rows = await db.fetch_all(
        """
        SELECT id, type, query_or_url, timestamp
        FROM history
        WHERE user_id = %s
        ORDER BY timestamp DESC
        LIMIT 500
        """,
        (session["user_id"],),
    )
    return jsonify([
        {
            "id": row[0],
            "type": row[1],
            "url": row[2],
            "timestamp": _format_ts(row[3]),
        }
        for row in rows
    ])


@app.route("/api/history", methods=["DELETE"])
async def clear_history():
    if "user_id" not in session:
        return jsonify({"error": "Not authenticated"}), 401

    await db.execute("DELETE FROM history WHERE user_id = %s", (session["user_id"],))
    return jsonify({"message": "History cleared"}), 200


@app.route("/api/history/<int:history_id>", methods=["DELETE"])
async def delete_history_item(history_id):
    if "user_id" not in session:
        return jsonify({"error": "Not authenticated"}), 401

    await db.execute(
        "DELETE FROM history WHERE id = %s AND user_id = %s",
        (history_id, session["user_id"]),
    )
    return jsonify({"message": "History item deleted"}), 200


# === DOWNLOADS ROUTES ===

@app.route("/api/downloads", methods=["GET"])
async def get_downloads():
    if "user_id" not in session:
        return jsonify({"error": "Not authenticated"}), 401

    rows = await db.fetch_all(
        """
        SELECT id, filename, file_path, file_size, mime_type, source_url, download_date
        FROM downloads
        WHERE user_id = %s
        ORDER BY download_date DESC
        LIMIT 500
        """,
        (session["user_id"],),
    )
    return jsonify([
        {
            "id": row[0],
            "filename": row[1],
            "file_path": row[2],
            "file_size": row[3],
            "mime_type": row[4],
            "source_url": row[5],
            "download_date": _format_ts(row[6]),
        }
        for row in rows
    ])


@app.route("/api/downloads", methods=["POST"])
async def record_download():
    if "user_id" not in session:
        return jsonify({"error": "Not authenticated"}), 401

    data = await request.get_json() or {}
    filename = data.get("filename")
    file_path = data.get("file_path")
    file_size = data.get("file_size", 0)
    mime_type = data.get("mime_type", "")
    source_url = data.get("source_url", "")

    if not all([filename, file_path]):
        return jsonify({"error": "Missing required fields"}), 400

    await db.execute(
        """
        INSERT INTO downloads (user_id, username, filename, file_path, file_size, mime_type, source_url)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        """,
        (session["user_id"], session.get("username"), filename, file_path, file_size, mime_type, source_url),
    )
    return jsonify({"message": "Download recorded"}), 200


@app.route("/api/downloads", methods=["DELETE"])
async def clear_downloads():
    if "user_id" not in session:
        return jsonify({"error": "Not authenticated"}), 401

    await db.execute("DELETE FROM downloads WHERE user_id = %s", (session["user_id"],))
    return jsonify({"message": "Downloads cleared"}), 200


@app.route("/api/downloads/<int:download_id>", methods=["DELETE"])
async def delete_download(download_id):
    if "user_id" not in session:
        return jsonify({"error": "Not authenticated"}), 401

    await db.execute(
        "DELETE FROM downloads WHERE id = %s AND user_id = %s",
        (download_id, session["user_id"]),
    )
    return jsonify({"message": "Download deleted"}), 200


# === EXTENSIONS ROUTES ===

def _offline_generate_extension(prompt: str) -> str:
    """Generate clean, working extension JS locally when Gemini API is not configured."""
    p = prompt.lower()
    if "dark" in p or "theme" in p or "night" in p:
        return (
            "// Dark Mode Extension\n"
            "document.documentElement.style.filter = 'invert(0.92) hue-rotate(180deg)';\n"
            "browser.log('Dark Mode applied');\n"
        )
    if "word" in p or "count" in p or "read" in p:
        return (
            "// Word Count & Reading Time Badge\n"
            "const words = (document.body.innerText || '').trim().split(/\\s+/).filter(Boolean).length;\n"
            "const mins = Math.max(1, Math.round(words / 200));\n"
            "browser.alert(`Page has ${words} words (~${mins} min read).`);\n"
        )
    if "highlight" in p or "link" in p:
        return (
            "// Highlight All Links\n"
            "document.querySelectorAll('a').forEach(a => {\n"
            "  a.style.outline = '2px solid #00cec9';\n"
            "  a.style.borderRadius = '4px';\n"
            "});\n"
            "browser.log('Highlighted all links on page');\n"
        )
    if "focus" in p or "minimal" in p or "clean" in p:
        return (
            "// Focus Mode: Hide distracting elements\n"
            "document.querySelectorAll('aside, .ad, [class*=\"banner\"]').forEach(el => {\n"
            "  el.style.display = 'none';\n"
            "});\n"
            "browser.log('Focus mode enabled');\n"
        )
    safe_comment = re.sub(r"[\r\n]+", " ", prompt)[:120]
    return (
        f"// Custom Extension: {safe_comment}\n"
        "browser.log('Extension active!');\n"
        "browser.onNavigate((url) => {\n"
        "  browser.log('Navigated to: ' + url);\n"
        "});\n"
    )


@app.route("/api/extensions", methods=["GET"])
async def get_extensions():
    if "user_id" not in session:
        return jsonify({"error": "Not authenticated"}), 401

    rows = await db.fetch_all(
        """
        SELECT id, name, description, code, enabled, created_at
        FROM extensions
        WHERE user_id = %s
        ORDER BY created_at DESC
        """,
        (session["user_id"],),
    )
    return jsonify([
        {
            "id": row[0],
            "name": row[1],
            "description": row[2],
            "code": row[3],
            "enabled": bool(row[4]),
            "created_at": _format_ts(row[5]),
        }
        for row in rows
    ])


@app.route("/api/extensions", methods=["POST"])
async def add_extension():
    if "user_id" not in session:
        return jsonify({"error": "Not authenticated"}), 401

    data = await request.get_json() or {}
    name = data.get("name")
    description = data.get("description", "")
    code = data.get("code")

    if not all([name, code]):
        return jsonify({"error": "Name and code are required"}), 400

    await db.execute(
        "INSERT INTO extensions (user_id, name, description, code, enabled) VALUES (%s, %s, %s, %s, 1)",
        (session["user_id"], name, description, code),
    )
    return jsonify({"message": "Extension added successfully"}), 201


@app.route("/api/extensions/<int:ext_id>/toggle", methods=["POST"])
async def toggle_extension(ext_id):
    if "user_id" not in session:
        return jsonify({"error": "Not authenticated"}), 401

    data = await request.get_json() or {}
    enabled = data.get("enabled")
    if enabled is None:
        return jsonify({"error": "Enabled state required"}), 400

    await db.execute(
        "UPDATE extensions SET enabled = %s WHERE id = %s AND user_id = %s",
        (1 if enabled else 0, ext_id, session["user_id"]),
    )
    return jsonify({"message": "Extension updated"}), 200


@app.route("/api/extensions/generate", methods=["POST"])
async def generate_extension():
    if "user_id" not in session:
        return jsonify({"error": "Not authenticated"}), 401

    data = await request.get_json() or {}
    prompt = (data.get("prompt") or "").strip()
    if not prompt:
        return jsonify({"error": "Prompt is required"}), 400

    api_key = os.getenv("GOOGLE_API_KEY") or os.getenv("API_KEY")
    if not api_key:
        return jsonify({"code": _offline_generate_extension(prompt), "mode": "offline-template"})

    try:
        import google.generativeai as genai

        genai.configure(api_key=api_key)
        try:
            model = genai.GenerativeModel("gemini-2.5-flash")
        except Exception:
            model = genai.GenerativeModel("gemini-pro")

        system_prompt = (
            "You are an expert JavaScript developer creating browser extensions.\n"
            "Generate ONLY valid JavaScript code (no markdown, no backticks).\n"
            "Available API: window.browserAPI with alert(msg), log(msg), onNavigate(cb)."
        )
        response = await asyncio.to_thread(
            model.generate_content, f"{system_prompt}\n\nUser Request: {prompt}"
        )
        generated_code = response.text.strip()
        for fence in ("```javascript", "```js", "```"):
            if generated_code.startswith(fence):
                generated_code = generated_code[len(fence):].strip()
        if generated_code.endswith("```"):
            generated_code = generated_code[:-3].strip()
        return jsonify({"code": generated_code, "mode": "gemini"})
    except Exception as e:
        logger.warning(f"AI Generation failed, falling back to template: {e}")
        return jsonify({"code": _offline_generate_extension(prompt), "mode": "offline-template"})


@app.route("/api/extensions/<int:ext_id>", methods=["DELETE"])
async def delete_extension(ext_id):
    if "user_id" not in session:
        return jsonify({"error": "Not authenticated"}), 401

    await db.execute(
        "DELETE FROM extensions WHERE id = %s AND user_id = %s",
        (ext_id, session["user_id"]),
    )
    return jsonify({"message": "Extension deleted"}), 200


@app.route("/<path:filename>")
async def serve_root_files(filename):
    return await send_from_directory(".", filename)


if __name__ == "__main__":
    app.run(debug=True, port=Config.PORT)
