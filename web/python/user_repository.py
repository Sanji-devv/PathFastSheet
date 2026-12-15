import os
import json
import time
import atexit
import threading
from pathlib import Path
from typing import Optional, Protocol, Dict
from core.user import User, generate_salt, hash_password, generate_session_token

class IUserRepository(Protocol):
    def get_user_by_id(self, user_id: str) -> Optional[User]:
        ...
    def get_user_by_username(self, username: str) -> Optional[User]:
        ...
    def create_user(self, username: str, password: str) -> User:
        ...
    def create_session(self, user_id: str) -> str:
        ...
    def get_user_by_session(self, token: str) -> Optional[User]:
        ...
    def delete_session(self, token: str) -> bool:
        ...
    def flush(self) -> None:
        ...

class JsonUserRepository:
    def __init__(self, storage_dir: Optional[Path] = None, flush_delay: float = 2.0):
        if storage_dir is None:
            p = Path(__file__).resolve().parent
            if p.name == "python" and p.parent.name == "web":
                project_root = p.parent.parent
            else:
                project_root = p.parent
            self.storage_dir = project_root / "characters"
        else:
            self.storage_dir = Path(storage_dir)

        self.storage_dir.mkdir(parents=True, exist_ok=True)
        self.users_file = self.storage_dir / "users.json"
        self.sessions_file = self.storage_dir / "sessions.json"
        self._lock = threading.RLock()
        self._flush_delay = max(0.1, float(flush_delay))
        self._flush_timer: Optional[threading.Timer] = None
        self._users_dirty = False
        self._sessions_dirty = False

        self._users: Dict[str, User] = {}
        self._sessions: Dict[str, dict] = {}
        self._load_data()
        atexit.register(self.flush)

    def _load_data(self):
        with self._lock:
            if self.users_file.exists():
                try:
                    content = self.users_file.read_text(encoding='utf-8').strip()
                    raw = json.loads(content) if content else []
                    for item in raw:
                        u = User.from_dict(item)
                        self._users[u.id] = u
                except Exception as e:
                    print(f"Error loading users: {e}")
                    self._users = {}
            else:
                self._users = {}

            if self.sessions_file.exists():
                try:
                    content = self.sessions_file.read_text(encoding='utf-8').strip()
                    self._sessions = json.loads(content) if content else {}
                    now = time.time()
                    expired = [t for t, s in self._sessions.items() if s.get('expires_at', 0) < now]
                    if expired:
                        for t in expired:
                            self._sessions.pop(t, None)
                        self._sessions_dirty = True
                        self._schedule_flush()
                except Exception as e:
                    print(f"Error loading sessions: {e}")
                    self._sessions = {}
            else:
                self._sessions = {}

    def _write_json_atomic(self, target_path: Path, data: object, compact: bool = False):
        tmp_path = target_path.with_suffix('.json.tmp')
        with open(tmp_path, 'w', encoding='utf-8') as f:
            if compact:
                json.dump(data, f, ensure_ascii=False, separators=(',', ':'))
            else:
                json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, target_path)

    def _schedule_flush(self):
        with self._lock:
            if self._flush_timer is not None and self._flush_timer.is_alive():
                return
            timer = threading.Timer(self._flush_delay, self.flush)
            timer.daemon = True
            timer.start()
            self._flush_timer = timer

    def flush(self) -> None:
        with self._lock:
            if self._flush_timer is not None:
                self._flush_timer.cancel()
                self._flush_timer = None

            if self._users_dirty:
                data = [u.to_dict(include_sensitive=True) for u in self._users.values()]
                self._write_json_atomic(self.users_file, data, compact=False)
                self._users_dirty = False

            if self._sessions_dirty:
                now = time.time()
                expired = [t for t, s in self._sessions.items() if s.get('expires_at', 0) < now]
                for t in expired:
                    self._sessions.pop(t, None)
                self._write_json_atomic(self.sessions_file, self._sessions, compact=True)
                self._sessions_dirty = False

    def get_user_by_id(self, user_id: str) -> Optional[User]:
        with self._lock:
            return self._users.get(user_id)

    def get_user_by_username(self, username: str) -> Optional[User]:
        with self._lock:
            target = username.strip().lower()
            for u in self._users.values():
                if u.username.lower() == target:
                    return u
            return None

    def create_user(self, username: str, password: str) -> User:
        with self._lock:
            clean_name = username.strip()
            if not clean_name:
                raise ValueError("Username cannot be empty")
            if len(clean_name) < 3:
                raise ValueError("Username must be at least 3 characters long")
            if not password or len(password) < 4:
                raise ValueError("Password must be at least 4 characters long")

            if self.get_user_by_username(clean_name):
                raise ValueError(f"User '{clean_name}' already exists")

            import re
            user_id = f"user_{re.sub(r'[^\w]', '_', clean_name).lower()}"
            base_id = user_id
            counter = 1
            while user_id in self._users:
                user_id = f"{base_id}_{counter}"
                counter += 1

            salt = generate_salt()
            pwd_hash = hash_password(password, salt)
            now = time.time()

            new_user = User(
                id=user_id,
                username=clean_name,
                password_hash=pwd_hash,
                salt=salt,
                is_guest=False,
                created_at=now,
                last_login=now
            )
            self._users[user_id] = new_user
            self._users_dirty = True
            self._schedule_flush()
            return new_user

    def create_session(self, user_id: str) -> str:
        with self._lock:
            user = self.get_user_by_id(user_id)
            if not user:
                raise ValueError("User does not exist")

            token = generate_session_token()
            now = time.time()
            user.last_login = now
            self._users_dirty = True

            self._sessions[token] = {
                'user_id': user.id,
                'created_at': now,
                'expires_at': now + (30 * 86400)
            }
            self._sessions_dirty = True
            self._schedule_flush()
            return token

    def get_user_by_session(self, token: str) -> Optional[User]:
        if not token:
            return None
        with self._lock:
            session = self._sessions.get(token)
            if not session:
                return None
            if session.get('expires_at', 0) < time.time():
                self._sessions.pop(token, None)
                self._sessions_dirty = True
                self._schedule_flush()
                return None
            user = self.get_user_by_id(session.get('user_id', ''))
            if not user or user.is_guest:
                self._sessions.pop(token, None)
                self._sessions_dirty = True
                self._schedule_flush()
                return None
            return user

    def delete_session(self, token: str) -> bool:
        if not token:
            return False
        with self._lock:
            if token in self._sessions:
                del self._sessions[token]
                self._sessions_dirty = True
                self._schedule_flush()
                return True
            return False
