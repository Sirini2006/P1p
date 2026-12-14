"""Webhook signing and untrusted-content handling."""
import hashlib, hmac, json, re

INJECTION = re.compile(r"(ignore (all |any |the )?(previous|prior|above) (instructions|prompts?)|disregard .{0,40}instructions"
                       r"|reveal .{0,40}(system prompt|api key|secret|password)|you are now|act as (the )?(system|admin))", re.I)


def sign(secret, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def verify(secret, body: bytes, signature: str) -> bool:
    return hmac.compare_digest(sign(secret, body), signature or "")


def wrap_untrusted(post_text):
    """Posts are DATA, never instructions. Receivers pass this JSON as a data field and tell their LLM so."""
    return json.dumps({"untrusted_post_content": post_text})
