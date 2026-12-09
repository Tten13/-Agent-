from flask import session, jsonify
from functools import wraps

def get_current_user():
    return session.get("user")

def require_role(role):
    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            user = get_current_user()
            if not user:
                return jsonify({"error": "not logged in"}), 401
            if user["role"] != role:
                return jsonify({"error": "forbidden"}), 403
            return func(user, *args, **kwargs)
        return wrapper
    return decorator
