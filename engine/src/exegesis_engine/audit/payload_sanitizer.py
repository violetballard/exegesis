"""Key classification and the audit payload sanitizer.

These are the rules every audit writer applies to a payload before it is
stored: which keys name a secret or carry content, how identifiers, errors
and digests are kept, and the fingerprint used when a value is withheld.
The action executor, the storage layer's audit insert and the workflow
services all call them, so they live in the audit package rather than in
the executor.
"""

from __future__ import annotations

import dataclasses
import json
import re
import threading
from typing import Any

from exegesis_engine.audit.redaction import (
    ALLOWLISTED_PROVENANCE_TYPES as _ALLOWLISTED_PROVENANCE_TYPES,
    CONTENT_IDENTIFIER_TOKENS as _CONTENT_IDENTIFIER_TOKENS,
    SENSITIVE_IDENTIFIER_TOKENS as _SENSITIVE_IDENTIFIER_TOKENS,
    STRICT_PRINCIPAL_RE as _STRICT_PRINCIPAL_RE,
    TRUSTED_ERROR_TYPES as _TRUSTED_ERROR_TYPES,
    FINGERPRINT_PREFIX_LENGTH as _FINGERPRINT_PREFIX_LENGTH,
    error_fingerprint as _error_fingerprint,
    identifier_fingerprint as _identifier_fingerprint,
    text_fingerprint as _text_fingerprint,
    is_event_id_key as _is_event_id_key,
    is_event_ids_key as _is_event_ids_key,
    is_path_like as _is_path_like,
    tokenize_identifier as _tokenize_identifier,
    audit_field_redaction_marker,
    is_allowlisted_reason_code,
    is_canonical_digest_or_fingerprint as _is_canonical_digest_or_fingerprint,
    is_opaque_structural_identifier,
    is_registered_action_id,
    is_safe_audit_usage_outcome,
    is_terminal_audit_status,
    is_terminal_audit_status_key,
    is_trusted_error_value,
    is_valid_redaction_envelope,
    json_sha256,
    normalize_audit_confidentiality_profile,
    sanitize_audit_event_id,
    sanitize_audit_event_name,
    sanitize_audit_payload,
)
from exegesis_engine.audit.secret_shapes import ACTION_SECRET_VALUE_RE as _SECRET_VALUE_RE, AWS_KEY_RE as _AWS_KEY_RE


# Exact keys, compared with underscores and hyphens removed, that no
# suffix in _SENSITIVE_SUFFIXES already catches. A key that ends in one
# of those suffixes does not need an entry here.
_PROVIDER_KEYS = frozenset({
    "agycall", "antigravitycall", "azureclientid", "azuretenantid", "cachedtokens",
    "claude4call", "clientid", "completiontokens", "csrftoken", "deepseekr2call",
    "deepseekv4call", "gcplayload", "gemini30call", "gpt5call", "gpt6call", "idtoken",
    "inputtokens", "llama4call", "llama5call", "logprobs", "mlxcall", "o3minicall",
    "o4minicall", "o5minicall", "outputtokens", "prefilltokens", "promptlogprobs",
    "prompttokens", "reasoningcontent", "reasoningtokens", "secret", "siliconflowaicall",
    "token", "tokenlogprobs", "toplogprobs", "totaltokens", "usage", "verificationtoken",
    "xsrftoken",
})


# Suffixes of a key with underscores and hyphens removed. No entry ends
# in another entry, except where the shorter one is token, secret or
# signature: is_sensitive_key can skip those three (a benign UI token,
# two event names), so a longer suffix such as accesstoken still
# decides on its own.
_SENSITIVE_SUFFIXES = frozenset({
    "accesskey", "accesstoken", "agencyswarmaicall", "anyscalecall", "apikey",
    "assemblyaicall", "auth", "authheader", "authkey", "authtoken", "autogptaicall",
    "awsprofile", "awsregion", "baichuancall", "basetencall", "bearer", "bearertoken",
    "blackboxaicall", "cafile", "capath", "cert", "certfile", "certificate", "certificatepath",
    "certkey", "certpath", "cipher", "clientkey", "clientsecret", "commandrcall", "conn",
    "connection", "connectionstring", "connstr", "connstring", "cookie", "cookies",
    "copilotaicall", "cozecall", "credential", "credentialfile", "credentialpath",
    "credentials", "crypt", "cryptokey", "dashscopeaicall", "databaseurl", "datakey", "dburi",
    "dburl", "decryptionkey", "deepgramcall", "doubaocall", "dsn", "elevenlabscall",
    "encryptionkey", "falaicall", "gcpclientemail", "gcpprojectid", "gemmacall", "goosecall",
    "gpg", "gpgkey", "gptengineeraicall", "hunyunaicall", "hyperboliccall", "internlmcall",
    "iv", "jwt", "keyfile", "keyid", "keypath", "keyring", "kimicall", "kubeconfig",
    "kubeconfigfile", "kubeconfigpath", "license", "llamacppcall", "llamafileaicall",
    "lmevalaicall", "ltxaicall", "ltxvideoaicall", "masterkey", "mentatcall", "metagptaicall",
    "mfa", "minimaxcall", "mlxlmcall", "mnemonic", "modalcall", "moonshotcall", "neetsaicall",
    "nimcall", "nonce", "oauthclientid", "octoaicall", "otp", "pass", "passcode", "passkey",
    "passphrasefile", "passphrasekey", "passphrasepath", "passwd", "password", "passwordfile",
    "passwordpath", "payload", "phicall", "phindaicall", "phrase", "pin", "poecall",
    "predibaseaicall", "private", "privatekey", "privkey", "publickey", "pw", "pwd",
    "qianfanaicall", "qwenaicall", "r1call", "rawcall", "refreshtoken", "response", "rootkey",
    "runpodcall", "runwayaicall", "salt", "secret", "secretfile", "secretid", "secretkey",
    "secrettoken", "seed", "serviceaccountfile", "serviceaccountjson", "serviceaccountkey",
    "serviceaccountpath", "session", "sessionkey", "sessions", "sessiontoken", "sglangcall",
    "signature", "signingkey", "ssh", "sshkey", "sslca", "sslkey", "stabilityaicall",
    "starcodercall", "superagiaicall", "systemfingerprint", "tabnineaicall", "tgicall",
    "token", "tokenfile", "tokenid", "tokenkey", "tokenpath", "totpkey", "usersecret",
    "vastaicall", "vllmcall", "volcenginecall", "windsurfaicall", "xinferencecall",
    "zhipuaicall",
})

# Compared with a key whose underscores and hyphens are removed.
_CONTENT_BEARING_KEYS = frozenset({
    "body", "comment", "contextsnippet", "contextsnippets", "description", "documentcontent",
    "excerpt", "input", "instruction", "instructions", "message", "newtitle", "note",
    "originaltext", "patchtext", "previewtext", "prompt", "prompts", "proposedtext", "query",
    "querytext", "rawtext", "resultdocumentcontent", "searchquery", "snippet", "snippets",
    "summary", "systeminstruction", "systemprompt", "target", "targetextra", "title",
    "titlehint", "userinstruction", "userprompt",
})


_RE_SPLIT_NON_ALNUM = re.compile(r'[^a-zA-Z0-9]')

_SECURITY_BEARING_TERMS = frozenset({"secret", "auth", "api", "ca"})

_DB_CA_INDICATORS = frozenset({
    "cafile", "capath", "keypath", "tokenpath", "certfile", "secretfile", "tokenfile", "keyfile",
    "certpath", "certificatepath", "credentialpath", "credentialfile", "passwordpath", "passwordfile",
    "passphrasepath", "passphrasefile", "sslca", "sslcert", "sslkey", "sslkeyfile", "sslcertfile",
    "sslcafile", "sslkeypath", "sslcertpath", "sslcapath", "dbsslca", "dbsslcert", "dbsslkey",
    "serviceaccountfile", "serviceaccountpath", "serviceaccountjson", "serviceaccountkey",
    "kubeconfig", "kubeconfigpath", "kubeconfigfile"
})

_BENIGN_TOKENS = frozenset({"modal", "animation", "minimum"})

_SENSITIVE_SUBSTRINGS = frozenset({
    "apikey",
    "privatekey",
    "secretkey",
    "clientsecret",
    "usersecret",
    "secretseed",
    "authseed",
    "passphrase",
    "password",
    "passwd",
    "passcode",
    "credential",
    "pwd",
    "authheader",
    "privatephrase",
    "masterphrase",
    "jwt",
    "cookie",
    "nonce",
    "csrf",
    "xsrf",
})

_NON_SENSITIVE_TOKEN_SUFFIXES = (
    "count", "counts", "tokens", "limit", "limits", "remaining",
    "used", "usage", "rate", "price", "cost", "size", "sizes",
    "index", "indices"
)

_SECURITY_TERMS = frozenset({
    "key", "api", "secret", "private", "auth", "credential", "token",
    "password", "passwd", "pass", "pwd", "crypt", "enc", "dec", "sign",
    "master", "root", "access", "bearer", "session", "user", "client",
    "ssh", "gpg", "license", "ssl", "tls", "cert", "certificate", "db", "database"
})

_STRONG_SECURITY_TERMS = frozenset(_SECURITY_TERMS - {"key"})

_TOKEN_RESTRICTED_INDICATORS = frozenset({"nim", "modal", "phi", "o1", "o3", "o4", "o5", "o5mini", "r1", "r2"})

_KEY_SENSITIVE_INDICATORS = frozenset({
    "api", "secret", "private", "auth", "crypt", "enc", "dec", "sign",
    "master", "root", "token", "access", "bearer", "session", "user",
    "client", "ssh", "gpg", "license", "pass", "ssl", "tls", "cert",
    "certificate", "db", "database", "modal",
    "postgres", "postgresql", "mysql", "oracle", "mongodb", "redis",
    "mssql", "sqlite", "mariadb", "snowflake", "clickhouse", "bigquery",
    "surrealdb", "arangodb", "faunadb", "orientdb", "ravendb", "neon", "planetscale", "cockroach", "cockroachdb", "scylla", "scylladb", "yugabyte", "yugabytedb", "tidb", "timescaledb", "timescale",
    "openai", "anthropic", "google", "aws", "gcp", "vertex", "azure",
    "gemini", "claude", "groq", "mistral", "deepseek", "cohere",
    "together", "ollama", "huggingface", "qwen", "magistral",
    "perplexity", "deepinfra", "cerebras", "sambanova", "fireworks",
    "openrouter", "lmstudio", "openwebui", "koboldcpp",
    "xai", "bedrock", "ai21", "voyage", "jina", "replicate", "deepl",
    "novita", "lepton", "nebius", "friendli",
    "cursor", "supermaven", "windsurf", "codeium", "tabnine", "continue",
    "qodo", "blackbox", "bito", "youai", "petalsai", "siliconflowai",
    "neets", "hunyuan", "dashscope", "qianfan", "runway", "runwayml",
    "ltx", "ltxvideo", "predibase", "camel", "autogpt", "metagpt",
    "babyagi", "superagi", "gptengineer", "swebench", "llamafile",
    "lmeval", "pgvector", "agencyswarm", "writer", "copilot", "pplx",
    "phind", "granite", "ai21labs",
    "mixtral", "codellama", "openllama", "tinyllama", "minicpm",
    "octoai", "anyscale", "gemma", "starcoder", "commandr", "minimax", "baichuan", "neetsai", "hunyunai", "deepseekr1", "qwenai", "zhipuai", "internlm",
    "doubao", "volcengine", "moonshot", "kimi", "coze", "goose", "mentat", "poe",
    "vllm", "sglang", "tgi", "llamacpp", "mlxlm", "xinference",
    "hyperbolic", "runpod", "vastai", "baseten", "falai", "stabilityai",
    "elevenlabs", "deepgram", "assemblyai",
    "github", "gitlab", "bitbucket", "cloudflare", "digitalocean", "supabase", "firebase",
    "wasabi", "backblaze", "minio", "localstack", "boto3", "boto", "s3", "gcs",
    "slack", "discord", "telegram", "twilio", "sendgrid", "mailgun", "stripe", "paypal",
    "braintree", "shopify", "salesforce", "hubspot", "zendesk", "jira", "confluence", "notion",
    "asana", "trello", "linear", "sentry", "datadog", "newrelic", "dynatrace", "sumologic",
    "splunk", "loggly", "papertrail",
    "pinecone", "weaviate", "qdrant", "milvus", "chroma", "chromadb", "neo4j", "elasticsearch", "elastic", "opensearch", "databricks", "langchain", "langsmith", "hf", "fal", "stability",
    "lancedb", "marqo", "vespa", "typesense", "meilisearch", "haystack", "llamaindex",
    "nim", "phi", "o1", "o3", "o4", "o5", "o5mini", "r1", "r2", "mlx",
    "vault", "hashicorp", "heroku", "vercel", "netlify", "okta", "auth0", "clerk",
    "onepassword", "1password", "bitwarden", "keycloak",
    "cafile", "capath", "keypath", "tokenpath", "certfile", "secretfile", "tokenfile",
    "certpath", "certificatepath", "credentialpath", "credentialfile", "passwordpath", "passwordfile",
    "passphrasepath", "passphrasefile",
    "gpt4", "gpt4o", "gpt5", "gpt6", "gpt7", "gpt8", "gpt9", "gpt10", "gpt11", "gpt14", "gpt15", "claude3", "claude35", "claude37", "claude4", "claude45", "claude5", "claude55", "claude6", "claude7", "claude8", "claude9", "claude12", "claude13", "gemini15", "gemini20", "gemini25", "gemini30", "gemini35", "gemini40", "gemini45", "gemini50", "gemini55", "gemini60", "gemini75", "gemini80", "o1mini", "o1preview", "o1pro", "o3mini", "o4mini", "o6mini", "llama3", "llama4", "llama5", "llama6", "llama7", "llama8", "llama9", "llama12", "llama13",
    "deepseekv3", "deepseekv4", "deepseekv5", "deepseekv6", "deepseekv7", "deepseekv10", "deepseekv11", "deepseekcoder", "deepseekr2", "deepseekr3", "deepseekr4", "deepseekr5", "deepseekr6", "deepseekr7", "deepseekr10", "deepseekr11", "mixtral8x7b", "mixtral8x22b", "internlm2", "internlm25", "qwen2", "qwen25", "qwen3", "qwen35", "qwen40", "qwen45", "codestral", "pixtral", "gemma3", "gemma4", "phi4", "phi5",
    "pocketbase", "appwrite", "nhost", "convex", "couchdb", "rethinkdb", "langgraph", "crewai", "autogen", "flowise", "aider", "devin", "cline", "lambdalabs", "linode", "vultr", "pgpass",
    "firestore", "dynamodb", "cosmosdb", "cassandra", "spanner", "alloydb", "documentdb", "langfuse", "phoenix", "arize", "openhands", "devika", "sweagent", "openinference", "render", "flyio", "railway", "resend", "postmark", "brevo", "kinde", "stytch", "descope",
    "memcached", "hashicorpvault", "sentrydsn", "oktaclient", "clerksecret", "superlinked", "singlestore", "turbopuffer", "upstash", "zilliz"
})

_NON_RESTRICTED_KEY_INDICATORS = frozenset(_KEY_SENSITIVE_INDICATORS - _TOKEN_RESTRICTED_INDICATORS)


class _ShownTextMemo:
    """A bounded memo for a classifier of untrusted text.

    It keeps an answer only for short text whose answer says the text may
    appear as given in an audit record (a key that is not sensitive, a safe
    identifier). Memory is then bounded by size and not only by count, and
    text the classifier withheld, such as a secret handed in as an id, is
    never held after the request that carried it.
    """

    def __init__(self, *, maxsize: int, max_text_len: int) -> None:
        self._maxsize = maxsize
        self._max_text_len = max_text_len
        self._entries: dict[tuple[str, int], bool] = {}
        self._lock = threading.Lock()

    def get(self, text: str, variant: int = 0) -> bool | None:
        if len(text) > self._max_text_len:
            return None
        return self._entries.get((text, variant))

    def keep(self, text: str, answer: bool, variant: int = 0) -> None:
        if len(text) > self._max_text_len:
            return
        with self._lock:
            if len(self._entries) >= self._maxsize:
                self._entries.pop(next(iter(self._entries)))
            self._entries[(text, variant)] = answer

    def __len__(self) -> int:
        return len(self._entries)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


_MEMO_MAX_ENTRIES = 8192
_MEMO_MAX_TEXT_LEN = 128
_SENSITIVE_KEY_MEMO = _ShownTextMemo(maxsize=_MEMO_MAX_ENTRIES, max_text_len=_MEMO_MAX_TEXT_LEN)


def is_sensitive_key(key: str) -> bool:
    if not isinstance(key, str):
        key = str(key)
    known = _SENSITIVE_KEY_MEMO.get(key)
    if known is not None:
        return known
    sensitive = _classify_sensitive_key(key)
    if not sensitive:
        _SENSITIVE_KEY_MEMO.keep(key, sensitive)
    return sensitive


def _classify_sensitive_key(key: str) -> bool:
    norm = key.lower().replace("_", "").replace("-", "")
    if norm in _PROVIDER_KEYS:
        return True

    tokens = set(_RE_SPLIT_NON_ALNUM.split(key.lower()))

    # Explicit security-bearing terms are always sensitive
    if tokens & _SECURITY_BEARING_TERMS:
        return True

    # Database and CA file/path indicators
    if any(ind in norm for ind in _DB_CA_INDICATORS):
        return True

    has_benign_token = bool(tokens & _BENIGN_TOKENS)

    for suffix in _SENSITIVE_SUFFIXES:
        if norm.endswith(suffix):
            if suffix == "signature" and norm in {"devicesignature", "eventsignature"}:
                continue
            if suffix in {"token", "secret"} and has_benign_token:
                continue
            return True

    # Substring checks for highly sensitive terms
    if any(s in norm for s in _SENSITIVE_SUBSTRINGS):
        return True

    if "secret" in norm:
        # "secret" as its own token has already returned above; here it is
        # inside a longer word, and a benign UI token next to it is enough
        # to leave the key alone.
        if not has_benign_token:
            return True

    if "token" in norm:
        if not has_benign_token:
            if not any(norm.endswith(sfx) for sfx in _NON_SENSITIVE_TOKEN_SUFFIXES):
                return True

    if "key" in norm:
        has_benign_norm = any(b in norm for b in _BENIGN_TOKENS)

        # 1. Separator / Distinct Token check
        # Check if the indicator is present as a distinct token.
        if tokens & _KEY_SENSITIVE_INDICATORS:
            # If there's a benign pattern in tokens (e.g., 'modal', 'animation', 'minimum'),
            # we require a strong security indicator token to mark the key as sensitive.
            required_terms = _STRONG_SECURITY_TERMS if has_benign_token else _SECURITY_TERMS
            if tokens & required_terms:
                return True

        # 2. No-separator / Concatenated check
        # If the key does not use separators (e.g. 'nimkey', 'modalapikey', 'openaikey'),
        # check for specific provider credential patterns.
        for ind in _TOKEN_RESTRICTED_INDICATORS:
            if ind in norm:
                required_terms = _STRONG_SECURITY_TERMS if (has_benign_norm or ind == "modal") else _SECURITY_TERMS
                if any(f"{ind}{sec}" in norm or f"{sec}{ind}" in norm for sec in required_terms):
                    return True

        if has_benign_norm:
            if any(sec in norm for sec in _STRONG_SECURITY_TERMS):
                if any(ind in norm for ind in _NON_RESTRICTED_KEY_INDICATORS):
                    return True
        else:
            if any(ind in norm for ind in _NON_RESTRICTED_KEY_INDICATORS):
                return True

    return False


_DOCUMENT_CONFIDENTIALITY_TERMS = {
    "titlehint",
    "title_hint",
}

_EXACT_NON_CONTENT_KEYS = frozenset({
    "path",
    "redacted_fields",
    "redacted_field_count",
    "action",
    "action_id",
    "sequence",
    "success",
    "error",
    "created_at",
    "updated_at",
    "timestamp",
    "decision_timestamp",
    "time",
    "target_range",
    "range",
    "doc_version",
    "document_version",
    "card_sha256",
    "card_char_count",
    "card_line_count",
    "value_fingerprint",
    "char_count",
    "line_count",
    "original_text_sha256",
    "proposed_text_sha256",
    "preview_text_sha256",
    "pre_document_hash",
    "post_document_hash",
    "item_type",
    "item_id",
    "basket_item_id",
    "document_id",
    "patch_id",
    "card_id",
    "model_id",
    "run_id",
    "source_run_id",
    "producing_model_id",
    "producing_provider",
    "producing_runtime",
    "provider",
    "runtime",
    "instruction_message_id",
    "workflow_run_id",
    "engine_run_id",
    "model_run_id",
    "request_digest",
    "decision_fingerprint",
    "intended_target",
    "initiator",
    "initiator_principal_id",
    "initiator_actor",
    "decision_maker",
    "decision_maker_principal_id",
    "decision_actor",
    "authoritative_principal",
    "mutation_actor",
    "mutation_kind",
    "is_hand_edit",
    "actor_kind",
    "action_kind",
    "entity_kind",
    "actor",
    "kind",
    "author_principal_id",
    "affected_segments",
    "fallback_attempts",
    "fallback_attempts_count",
    "non_authoring",
    "authorship_claim",
    "status",
    "outcome",
    "mode",
    "type",
    "version",
    "sha256",
    "redaction_policy",
    "merge_policy",
    "instruction_hash",
    "proposal_id",
    "proposal_status",
    "schema_version",
    "device_signature",
    "causal_parent_event_ids",
    "parent_version_ids",
    "origin_actor_kind",
    "device_instance_id",
    "device_sequence",
    "signature_valid",
    "confidentiality_profile",
    "provider_lock",
    "local_full_transcript_permitted",
    "generation_mode",
    "execution_mode",
    "model_outcome",
    "terminal_outcome",
    "validation_status",
    "preview_status",
    "card_schema_id",
    "category",
    "doc_type",
    "provider_kind",
    "locality",
    "decision",
    "scope",
    "intent",
    "event_type",
    "error_type",
    "error_name",
    "exception_type",
    "resolution_actor",
    "id",
    "request_event_name",
    "response_event_name",
    "event_name",
    "provenance_type",
    "source",
    "confirmation_source",
    "old_profile",
    "new_profile",
    "profile",
    "event_signature",
    "signature",
    "restore_mode",
    "continued_from_patch_decision",
    "normal",
    "safe",
    "key_name",
    "priority",
    "key",
    "user_role",
    "role",
    "content_length",
    "basket_size",
    "clean_id",
    "trash_id",
    "display_label",
    "doc_types",
    "raw_workflow_card_type",
    "project_id_or_path",
    "project_path",
    "target_doc_id",
    "target_document",
    "author",
    "model",
    "temp",
    "temperature",
    "top_p",
    "max_tokens",
    "rollback_error",
    "error_message",
    "plan_tag",
    "draft_tag",
    "revision_tag",
    "selection_tag",
    "title_hint_fingerprint",
    "original_title_fingerprint",
    "output_title_fingerprint",
    "candidate_ref_sha256",
    "workflow_card_type_ref_sha256",
    "card_schema_ref_sha256",
    "original_output_sha256",
    "action_ref_sha256",
    "card_ref_sha256",
    "workflow_card_ref_sha256",
    "action_id_sha256",
    "document_content_sha256",
    "decision_reason_sha256",
    "target_document_id_sha256",
    "patch_id_sha256",
    "card_id_sha256",
    "document_id_sha256",
    "item_id_sha256",
    "digest",
    "snippet_set_digest",
    "withheld_payload_digests",
    "withheld_payload_digest",
    "input_fingerprint",
    "output_fingerprint",
    "execution_fingerprint",
    "error_fingerprint",
    "rollback_error_fingerprint",
    "reason_fingerprint",
    "context_fingerprint",
    "persisted_payload_fingerprint",
    "feedback_sha256",
    "provenance_sha256",
    "content_sha256",
    "source_hash",
    "raw_source_hash",
    "text_hash",
    "query_hash",
    "query_fingerprint",
})

_TRUSTED_DIGEST_FINGERPRINT_KEYS = frozenset({
    "card_sha256",
    "original_text_sha256",
    "proposed_text_sha256",
    "preview_text_sha256",
    "original_output_sha256",
    "candidate_ref_sha256",
    "workflow_card_type_ref_sha256",
    "card_schema_ref_sha256",
    "action_ref_sha256",
    "card_ref_sha256",
    "workflow_card_ref_sha256",
    "action_id_sha256",
    "document_content_sha256",
    "decision_reason_sha256",
    "target_document_id_sha256",
    "patch_id_sha256",
    "card_id_sha256",
    "document_id_sha256",
    "item_id_sha256",
    "pre_document_hash",
    "post_document_hash",
    "sha256",
    "digest",
    "request_digest",
    "snippet_set_digest",
    "withheld_payload_digests",
    "withheld_payload_digest",
    "decision_fingerprint",
    "input_fingerprint",
    "output_fingerprint",
    "execution_fingerprint",
    "error_fingerprint",
    "rollback_error_fingerprint",
    "value_fingerprint",
    "title_hint_fingerprint",
    "original_title_fingerprint",
    "output_title_fingerprint",
    "reason_fingerprint",
    "context_fingerprint",
    "context_digest",
    "context_digest_fingerprint",
    "withheld_payload_digest_fingerprint",
    "withheld_payload_digests_fingerprint",
    "persisted_payload_fingerprint",
    "feedback_sha256",
    "provenance_sha256",
    "content_sha256",
    "source_hash",
    "raw_source_hash",
    "text_hash",
    "query_hash",
    "query_fingerprint",
    "query_text_sha256",
    "trash_path_fingerprint",
    "new_profile_fingerprint",
    "old_profile_fingerprint",
    "confidentiality_profile_fingerprint",
    "snippet_hashes",
})

_NON_CONTENT_METRIC_SUFFIXES = (
    "count",
    "char_count",
    "line_count",
    "charcount",
    "linecount",
    "length",
    "size",
    "bytes",
    "version",
    "range",
    "type",
    "mode",
    "status",
    "outcome",
    "action",
    "decision",
    "profile",
    "path",
    "created_at",
    "updated_at",
    "timestamp",
    "time",
    "kind",
    "actor_kind",
    "action_kind",
    "entity_kind",
    "actor",
    "initiator",
    "decision_maker",
    "authoritative_principal",
    "mutation_actor",
    "mutation_kind",
    "is_hand_edit",
)

_CONTENT_TERMS = frozenset({
    "body",
    "comment",
    "comments",
    "content",
    "contents",
    "context",
    "contexts",
    "context_snippet",
    "context_snippets",
    "contextsnippet",
    "contextsnippets",
    "description",
    "descriptions",
    "document_content",
    "documentcontent",
    "excerpt",
    "excerpts",
    "input",
    "inputs",
    "instruction",
    "instructions",
    "message",
    "messages",
    "note",
    "notes",
    "original_text",
    "originaltext",
    "preview_text",
    "previewtext",
    "prompt",
    "prompts",
    "proposed_text",
    "proposedtext",
    "query",
    "queries",
    "raw_text",
    "rawtext",
    "response",
    "responses",
    "result_document_content",
    "resultdocumentcontent",
    "search_query",
    "searchquery",
    "snippet",
    "snippets",
    "summary",
    "system_instruction",
    "systeminstruction",
    "system_prompt",
    "systemprompt",
    "text",
    "texts",
    "title_hint",
    "titlehint",
    "user_instruction",
    "userinstruction",
    "user_prompt",
    "userprompt",
})

_EXACT_NON_CONTENT_KEYS_NORM = frozenset(k.replace("-", "").replace("_", "") for k in _EXACT_NON_CONTENT_KEYS)

_CONTENT_IDENTIFIER_STEMS = (
    "prompt",
    "instruction",
    "query",
    "searchquery",
    "userprompt",
    "systemprompt",
    "userinstruction",
    "systeminstruction",
    "rawtext",
    "snippet",
    "summary",
    "excerpt",
    "note",
    "comment",
    "message",
    "content",
    "text",
)


def _is_content_bearing_identifier_key(key: str) -> bool:
    if not isinstance(key, str):
        return False
    norm_exact = key.strip().lower()
    norm_no_sep = norm_exact.replace("-", "").replace("_", "")
    if norm_exact in _EXACT_NON_CONTENT_KEYS or norm_no_sep in _EXACT_NON_CONTENT_KEYS_NORM:
        return False
    matched_sfx: str | None = None
    for sfx in ("_ids", "-ids", "ids", "_id", "-id", "id"):
        sfx_clean = sfx.replace("-", "").replace("_", "")
        if norm_no_sep.endswith(sfx_clean) and len(norm_no_sep) > len(sfx_clean):
            matched_sfx = sfx_clean
            break
    if matched_sfx is None:
        return False
    prefix = norm_no_sep[:-len(matched_sfx)]
    return any(prefix == stem or prefix.endswith(stem) for stem in _CONTENT_IDENTIFIER_STEMS)


def is_non_content_key(key: str) -> bool:
    if not isinstance(key, str):
        return False
    norm_exact = key.strip().lower()
    norm_no_sep = norm_exact.replace("-", "").replace("_", "")

    # 1. Exact non-content keys
    if norm_exact in ("original_card_type", "card_type", "original_title", "title_hint", "title", "output_title") or norm_exact.endswith("title_hint") or norm_exact.endswith("original_title"):
        return False
    if norm_exact in _EXACT_NON_CONTENT_KEYS or norm_no_sep in _EXACT_NON_CONTENT_KEYS_NORM:
        return True

    # 2. Content-bearing identifier keys (prompt_id, instruction_id, query_id, etc.) are NOT non-content
    if _is_content_bearing_identifier_key(key):
        return False

    # 3. Metric and provenance suffixes (counts, line counts, char counts, hashes, timestamps, statuses, etc.)
    for sfx in _NON_CONTENT_METRIC_SUFFIXES:
        sfx_clean = sfx.replace("_", "")
        if (
            norm_exact.endswith(f"_{sfx}")
            or norm_exact.endswith(f"-{sfx}")
            or norm_exact.endswith(f"_{sfx_clean}")
            or norm_exact.endswith(f"-{sfx_clean}")
        ):
            return True

    for sfx in _NON_CONTENT_METRIC_SUFFIXES:
        sfx_title = sfx.replace("_", "").title()
        if key.endswith(sfx_title) and len(key) > len(sfx_title):
            prefix_char = key[-len(sfx_title) - 1]
            if prefix_char.islower() or prefix_char.isdigit():
                return True

    # 4. Generic identifier suffixes (custom_id, widget_id, basket_item_ids, etc.)
    if (
        norm_exact.endswith("_id")
        or norm_exact.endswith("-id")
        or (key.endswith("Id") and len(key) > 2)
        or norm_exact.endswith("_ids")
        or norm_exact.endswith("-ids")
        or (key.endswith("Ids") and len(key) > 3)
    ):
        return True

    return False


_CONTENT_CONTAINER_TERMS = frozenset({
    "body",
    "comment",
    "comments",
    "content",
    "contents",
    "contextsnippet",
    "contextsnippets",
    "contexts",
    "description",
    "descriptions",
    "documentcontent",
    "excerpt",
    "excerpts",
    "input",
    "instruction",
    "instructions",
    "message",
    "messages",
    "note",
    "notes",
    "originaltext",
    "previewtext",
    "prompt",
    "prompts",
    "proposedtext",
    "query",
    "queries",
    "rawtext",
    "response",
    "responses",
    "resultdocumentcontent",
    "searchquery",
    "snippet",
    "snippets",
    "summary",
    "systeminstruction",
    "systemprompt",
    "text",
    "texts",
    "titlehint",
    "title_hint",
    "userinstruction",
    "userprompt",
})


def is_content_container_key(key: str) -> bool:
    if not isinstance(key, str):
        return False
    if _is_content_bearing_identifier_key(key):
        return True
    if is_non_content_key(key):
        return False
    return _is_content_container_norm(key.lower().replace("_", "").replace("-", ""))


def _is_content_container_norm(norm: str) -> bool:
    """The container rule on a key already lowered and stripped of _ and -."""
    return (
        norm in _CONTENT_CONTAINER_TERMS
        or norm.endswith("instruction")
        or norm.endswith("instructions")
        or norm.endswith("prompt")
        or norm.endswith("prompts")
        or norm.endswith("query")
        or norm.endswith("queries")
        or norm.endswith("snippet")
        or norm.endswith("snippets")
        or norm.endswith("summary")
        or norm.endswith("body")
        or norm.endswith("excerpt")
        or norm.endswith("excerpts")
        or norm.endswith("content")
        or norm.endswith("contents")
        or norm.endswith("text")
        or norm.endswith("texts")
    )


def is_content_key(key: str) -> bool:
    if not isinstance(key, str):
        return False
    if _is_content_bearing_identifier_key(key):
        return True
    if is_non_content_key(key):
        return False
    norm = key.lower().replace("_", "").replace("-", "")
    if norm in _EXACT_NON_CONTENT_KEYS or norm in _EXACT_NON_CONTENT_KEYS_NORM:
        return False
    # The two tests is_content_container_key starts with were made above.
    return _is_content_container_norm(norm) or _is_content_bearing_norm(norm)


def _is_content_bearing_norm(norm: str) -> bool:
    return (
        norm in _CONTENT_BEARING_KEYS
        or norm in _DOCUMENT_CONFIDENTIALITY_TERMS
        or norm.endswith("titlehint")
    )


def payload_fingerprint(val: Any) -> str:
    # A string can hold an unpaired surrogate, which a JSON reply carries as an
    # escape. Strict UTF-8 refuses it, and a fingerprint that raises stops the
    # request before anything is recorded. Other text encodes as before.
    return json_sha256(val, errors="surrogatepass")


_SAFE_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9._:@/\[\]+-]+$")
_SAFE_REDACTED_ERROR_RE = re.compile(
    r"^(?:[A-Za-z_][A-Za-z0-9_]*: )?\[fingerprint:[0-9a-fA-F]{16,64}\]$"
)
_CANONICAL_HASH_RE = re.compile(
    r"^(?:[0-9a-fA-F]{8,128}|\[IDENTITY_SHA256\][0-9a-fA-F]{16,64}|fts_[0-9a-fA-F]{16,64}|doc:[0-9a-fA-F]{8,64}|sha256:[0-9a-fA-F]{16,128})$"
)


def is_canonical_digest_or_fingerprint(val: object, key_context: str = "") -> bool:
    return _is_canonical_digest_or_fingerprint(val, key_context=key_context)
_SENSITIVE_INDICATORS = ("sk-", "ghp_", "gho_", "ghu_", "ghs_", "ghr_", "xoxb-", "xoxp-", "xapp-", "aizasy")


_SAFE_IDENTIFIER_MEMO = _ShownTextMemo(maxsize=_MEMO_MAX_ENTRIES, max_text_len=_MEMO_MAX_TEXT_LEN)


def _is_safe_canonical_identifier_str(val: str, max_len: int = 128) -> bool:
    # Text longer than the limit is refused before the memo is consulted,
    # so an oversized value is never held; only values found safe are kept.
    if len(val) > max_len:
        return False
    if _SAFE_IDENTIFIER_MEMO.get(val, max_len):
        return True
    safe = _classify_safe_canonical_identifier(val, max_len)
    if safe:
        _SAFE_IDENTIFIER_MEMO.keep(val, safe, max_len)
    return safe


def _classify_safe_canonical_identifier(val: str, max_len: int) -> bool:
    val_clean = val.strip()
    if not val_clean or len(val_clean) > max_len:
        return False
    if any(ord(c) < 32 or ord(c) >= 127 for c in val):
        return False
    if any(c in "\r\n\t\x0b\x0c" for c in val):
        return False
    if "\\" in val or ".." in val or "~" in val:
        return False
    if val.startswith("/"):
        return False
    if len(val) >= 2 and val[1] == ":" and val[0].isalpha():
        return False
    if val.count("/") > 1 and not val.startswith(".trash/documents/"):
        return False
    if _SAFE_REDACTED_ERROR_RE.fullmatch(val):
        if not is_trusted_error_value(val):
            return False
    elif not _SAFE_IDENTIFIER_RE.fullmatch(val):
        return False
    val_lower = val.lower()
    tokens = _tokenize_identifier(val)
    if (tokens & _SENSITIVE_IDENTIFIER_TOKENS) or (tokens & _CONTENT_IDENTIFIER_TOKENS):
        return False
    for tok in tokens:
        for st in _SENSITIVE_IDENTIFIER_TOKENS:
            if len(st) >= 4 and (tok.startswith(st) or tok.endswith(st)):
                return False
        for ct in _CONTENT_IDENTIFIER_TOKENS:
            if len(ct) >= 4 and ct != "note" and (tok.startswith(ct) or tok.endswith(ct)):
                return False
    if any(val_lower.startswith(ind) for ind in _SENSITIVE_INDICATORS):
        return False
    if _SECRET_VALUE_RE.search(val) or _AWS_KEY_RE.search(val):
        return False
    return True


def is_safe_canonical_identifier(val: object, max_len: int = 128) -> bool:
    if not isinstance(val, str):
        return False
    return _is_safe_canonical_identifier_str(val, max_len)


_KNOWN_EXCEPTION_NAMES = frozenset({
    "Exception",
    "BaseException",
    "RuntimeError",
    "ValueError",
    "TypeError",
    "KeyError",
    "IndexError",
    "AttributeError",
    "IOError",
    "OSError",
    "FileNotFoundError",
    "PermissionError",
    "TimeoutError",
    "ConnectionError",
    "OperationalError",
    "DatabaseError",
    "IntegrityError",
    "ProgrammingError",
    "RollbackError",
    "MutationRollbackError",
    "PolicyViolationError",
    "ValidationError",
    "DraftingError",
    "RevisionError",
    "RetrievalError",
})


def format_redacted_error(val: object, default_type: str = "RuntimeError") -> str:
    """Format an exception or error message as an allowlisted error type plus message fingerprint.

    Guarantees no raw free-form exception strings or research content are preserved in audit stores.
    """
    safe_default = (
        default_type
        if is_safe_canonical_identifier(default_type, max_len=64) and default_type in _TRUSTED_ERROR_TYPES
        else "RuntimeError"
    )

    if isinstance(val, BaseException):
        exc_type = type(val).__name__.strip().replace("\x00", "")
        raw_msg = str(val).strip().replace("\x00", "")
        safe_type = exc_type if (
            is_safe_canonical_identifier(exc_type, max_len=64)
            and not any(c in exc_type for c in " \t\r\n")
            and exc_type in _TRUSTED_ERROR_TYPES
        ) else safe_default
        if not raw_msg:
            return safe_type
        return _error_fingerprint(safe_type, raw_msg)

    if val is None:
        return safe_default

    s_val = str(val).strip().replace("\x00", "")
    if not s_val:
        return safe_default

    if is_trusted_error_value(s_val):
        return s_val

    # If it starts with "ExcType: ..."
    if ": " in s_val:
        prefix, _ = s_val.split(": ", 1)
        prefix_clean = prefix.strip()
        safe_type = prefix_clean if (
            is_safe_canonical_identifier(prefix_clean, max_len=64)
            and not any(c in prefix_clean for c in " \t\r\n")
            and prefix_clean in _TRUSTED_ERROR_TYPES
        ) else safe_default
        return _error_fingerprint(safe_type, s_val)

    return _error_fingerprint(safe_default, s_val)


def sanitize_untrusted_identifier(
    val: object,
    *,
    prefix: str = "id",
    max_len: int = 128,
    fallback: str | None = None,
) -> str | None:
    if val is None:
        return fallback
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        val = str(val)
    if not isinstance(val, str):
        return _identifier_fingerprint(prefix, _text_fingerprint(str(val)))
    val_str = val.strip()
    if not val_str:
        return fallback
    if prefix in {"event", "evt"} or prefix.endswith(("-event", "-evt", "_event", "_evt")):
        from exegesis_engine.audit.redaction import sanitize_audit_event_id
        return sanitize_audit_event_id(val)
    if prefix in {"doc", "document", "source-doc", "source-document", "target-doc", "target-document"}:
        from exegesis_engine.audit.redaction import is_opaque_structural_identifier

        # Document identifiers share the audit sink's finite filename
        # vocabulary, so the two sanitizers must agree on what stays queryable.
        if is_opaque_structural_identifier(val_str, key_context="document_id"):
            return val_str
    if prefix in {"principal", "actor", "user", "author", "initiator"}:
        if _STRICT_PRINCIPAL_RE.fullmatch(val_str):
            tokens = _tokenize_identifier(val_str)
            if not (tokens & _SENSITIVE_IDENTIFIER_TOKENS):
                return val_str
        return _identifier_fingerprint(prefix, _text_fingerprint(val))
    if is_safe_canonical_identifier(val_str, max_len=max_len):
        return val_str
    return _identifier_fingerprint(prefix, _text_fingerprint(val))



def _identifier_prefix_for_key(key: str) -> str:
    norm = key.lower().replace("-", "_")
    for known in (
        "source_run",
        "workflow_run",
        "engine_run",
        "model_run",
        "run",
        "producing_model",
        "model",
        "document",
        "patch",
        "card",
        "basket_item",
        "item",
        "plan",
        "draft",
        "revision",
        "selection",
        "author",
        "principal",
        "actor",
        "user",
        "initiator",
    ):
        if norm.startswith(known):
            return known.replace("_", "-")
    if norm.endswith("_ids"):
        prefix = norm[:-4].replace("_", "-")
        return prefix or "item"
    if norm.endswith("_id"):
        prefix = norm[:-3].replace("_", "-")
        return prefix or "id"
    if key.endswith("Ids") and len(key) > 3:
        return key[:-3].lower()
    if key.endswith("Id") and len(key) > 2:
        return key[:-2].lower()
    return "id"


_AUDIT_STRUCTURAL_IDENTIFIER_KEYS = frozenset({
    "action", "event_name", "request_event_name", "response_event_name",
})


def _sanitize_audit_structural_identifier(key_context: str, value: str) -> str | None:
    """Return a canonical audit structural value, or None to fingerprint it."""
    if key_context not in _AUDIT_STRUCTURAL_IDENTIFIER_KEYS:
        return value
    if key_context == "action":
        return value if is_registered_action_id(value) else None
    if key_context.endswith("event_name"):
        safe_name = sanitize_audit_event_name(value)
        return safe_name if safe_name == value and value.startswith("action.") else None
    return value if value == "unknown" else None


_SECRET_NAME_TOKENS = frozenset(
    {"password", "passphrase", "secret", "credential", "apikey", "authtoken", "privatekey"}
)


def _names_a_secret(key: str) -> bool:
    """Whether the executor withholds a key's value with no digest at all.

    The audit sanitizer's credential rule matches by suffix and leaves other
    keys their fingerprint envelopes. A value the executor redacts because its
    key names a secret anywhere in the name gets no digest either, since an
    unsalted digest of a short secret can be confirmed by guessing.
    """
    from exegesis_engine.audit.redaction import (
        is_credential_key as _is_credential_key,
        tokenize_identifier as _tokenize_identifier,
    )

    return _is_credential_key(key) or bool(_tokenize_identifier(key) & _SECRET_NAME_TOKENS)


_MAX_SANITIZE_DEPTH = 100

# Keys whose value is an identifier the sanitizer keeps only in an opaque,
# structural form. A scalar under one of these, or under a key ending in an
# id or ids suffix, is checked as an identifier.
_IDENTIFIER_KEYS = frozenset({
    "source_run_id", "run_id", "model_run_id", "workflow_run_id", "engine_run_id",
    "producing_model_id", "producing_provider", "producing_runtime", "provider", "runtime",
    "model_id", "document_id", "patch_id", "card_id", "item_id", "basket_item_id",
    "target_document_id", "target_doc_id", "target_document", "intended_target", "author", "model",
    "plan_tag", "draft_tag", "revision_tag", "selection_tag",
})

# Principal ids that the actor rule below decides instead of the identifier
# rule.
_PRINCIPAL_ID_KEYS = frozenset({"author_principal_id", "initiator_principal_id", "author_id", "user_id"})

# Keys naming who acted; a value is kept only when the audit sanitizer keeps it.
_ACTOR_KEYS = frozenset({
    "actor", "actor_kind", "author", "author_id", "author_principal_id",
    "authoritative_principal", "committed_by", "content_origin_actor",
    "content_origin_actor_kind", "decision_actor", "decision_maker", "initiator",
    "initiator_principal_id", "mutation_actor", "origin_actor_kind", "principal",
    "requested_by", "resolution_actor", "user_id",
})

_SAFE_CARD_TYPES = frozenset({
    "draft", "rewrite", "analysis", "evidence", "review", "patch", "note",
    "session", "plan", "summary", "basket", "card", "generic",
})

_ERROR_KEYS = frozenset({"error", "rollback_error", "error_message", "exception", "exc", "error_detail", "model_error"})
_ERROR_TEXT_KEYS = frozenset({"errors", "error_type", "error_name", "exception_type", "failure_type"})
_ERROR_TEXT_SUFFIXES = ("_errors", "_error_type", "_exception_type", "_failure_type", "_error_message", "_error_detail")
_DIGEST_KEYS = frozenset({"sha256", "fingerprint", "digest", "hash", "hashes", "fingerprints", "digests"})
_DIGEST_SUFFIXES = ("_sha256", "_fingerprint", "_digest", "_hash", "_hashes", "_fingerprints", "_digests")


def _is_identifier_key(key: str) -> bool:
    return (
        key in _IDENTIFIER_KEYS
        or key.endswith(("_id", "-id", "_ids", "-ids"))
        or (key.endswith("Id") and len(key) > 2)
        or (key.endswith("Ids") and len(key) > 3)
    )


def _is_error_key(key: str) -> bool:
    """A key whose value is an error: replaced by a redacted error and a digest."""
    return key in _ERROR_KEYS or key.endswith(("_error", "-error"))


def _is_error_text_key(key: str) -> bool:
    """An error key, or a key naming an error's type, name or detail text."""
    return _is_error_key(key) or key in _ERROR_TEXT_KEYS or key.endswith(_ERROR_TEXT_SUFFIXES)


def _is_digest_key(key: str) -> bool:
    return key in _TRUSTED_DIGEST_FINGERPRINT_KEYS or key in _DIGEST_KEYS or key.endswith(_DIGEST_SUFFIXES)


def _redaction_path(path: tuple[str, ...], key_context: str) -> str:
    return ".".join(path) if path else key_context


def _error_digest(text: str) -> str:
    """The digest an error or digest key's redaction record carries.

    It is sixteen hexadecimal characters of the SHA-256 of the raw text, where
    every other record carries payload_fingerprint (the SHA-256 of the JSON
    text). Both forms are already in stored audit rows, so neither changes.
    """
    return _text_fingerprint(text)[:_FINGERPRINT_PREFIX_LENGTH]


def _fingerprinted(text: str, where: str, fp: str | None = None) -> tuple[dict[str, object], list[dict[str, object]]]:
    """Replace ``text`` by its fingerprint envelope and record where."""
    if fp is None:
        fp = payload_fingerprint(text)
    return {"value_fingerprint": fp, "char_count": len(text)}, [{"path": where, "value_fingerprint": fp}]


def _withheld(where: str) -> tuple[str, list[dict[str, object]]]:
    return "[REDACTED]", [{"path": where, "redacted": True}]


def _opens_content_context(key: str) -> bool:
    """is_content_key(key) or is_content_container_key(key), in one pass."""
    if _is_content_bearing_identifier_key(key):
        return True
    if is_non_content_key(key):
        return False
    norm = key.lower().replace("_", "").replace("-", "")
    if _is_content_container_norm(norm):
        return True
    if norm in _EXACT_NON_CONTENT_KEYS or norm in _EXACT_NON_CONTENT_KEYS_NORM:
        return False
    return _is_content_bearing_norm(norm)


def _scalar_is_content(val: Any, key_context: str, in_content_context: bool) -> bool:
    if in_content_context:
        return not (isinstance(val, (int, float, bool)) and is_non_content_key(key_context))
    if key_context in ("card_type", "original_card_type", "output_card_type"):
        return not (isinstance(val, str) and val in _SAFE_CARD_TYPES)
    return is_content_key(key_context)


def _sanitize_identifier_scalar(
    val: Any, s_val: str, key_context: str, where: str
) -> tuple[Any, list[dict[str, object]]]:
    if is_opaque_structural_identifier(val, key_context):
        return val, []
    fp = payload_fingerprint(s_val)
    if key_context in ("document_id", "trash_id") or ("/" in s_val or "\\" in s_val or _is_path_like(s_val)):
        return _fingerprinted(s_val, where, fp)
    clean_id = _identifier_fingerprint(_identifier_prefix_for_key(key_context), fp)
    if isinstance(val, str) and clean_id != val:
        return clean_id, [{"path": where, "value_fingerprint": fp}]
    return clean_id, []


def _sanitize_text_by_key(
    s_val: str, key_context: str, where: str, in_content_context: bool
) -> tuple[Any, list[dict[str, object]]]:
    """A text leaf under a key no earlier rule decided."""
    if _is_error_text_key(key_context):
        default_t = "RollbackError" if "rollback" in key_context else "RuntimeError"
        formatted = format_redacted_error(s_val, default_type=default_t)
        if is_trusted_error_value(s_val):
            return s_val, []
        return formatted, [{"path": where, "value_fingerprint": _error_digest(s_val)}]
    if _is_digest_key(key_context):
        if is_canonical_digest_or_fingerprint(s_val, key_context=key_context):
            return s_val, []
        return _fingerprinted(s_val, where, _error_digest(s_val))
    if is_terminal_audit_status_key(key_context):
        clean = s_val.strip()
        return (clean, []) if is_terminal_audit_status(clean) else _fingerprinted(s_val, where)
    if key_context == "usage_outcome" or key_context.endswith("_usage_outcome"):
        return (s_val, []) if is_safe_audit_usage_outcome(s_val) else _fingerprinted(s_val, where)
    if (profile := normalize_audit_confidentiality_profile(key_context, s_val)) is not None:
        return profile, []
    if key_context == "provenance_type" or key_context.endswith("_provenance_type"):
        if s_val == "[REDACTED]" or s_val in _ALLOWLISTED_PROVENANCE_TYPES:
            return s_val, []
        return _fingerprinted(s_val, where)
    if key_context in _ACTOR_KEYS:
        if sanitize_audit_payload({key_context: s_val}).get(key_context) == s_val:
            return s_val, []
        return _fingerprinted(s_val, where)
    if (
        not in_content_context
        and (not key_context or is_non_content_key(key_context))
        and is_safe_canonical_identifier(s_val, max_len=128)
    ):
        return s_val, []
    return _fingerprinted(s_val, where)


def _sanitize_scalar(
    val: str | bytes | bytearray | memoryview | int | float | bool,
    key_context: str,
    path: tuple[str, ...],
    in_content_context: bool,
) -> tuple[Any, list[dict[str, object]]]:
    is_text = isinstance(val, (str, bytes, bytearray, memoryview))
    s_val = bytes(val).decode("utf-8", errors="replace") if isinstance(val, (bytes, bytearray, memoryview)) else str(val)
    where = _redaction_path(path, key_context)
    is_content = _scalar_is_content(val, key_context, in_content_context)

    # References use the same canonicalization as audit primary keys, including
    # secret-like caller IDs; content and sensitive keys remain redacted.
    if (
        not is_content
        and not is_sensitive_key(key_context)
        and (_is_event_id_key(key_context) or _is_event_ids_key(key_context))
    ):
        clean_id = sanitize_audit_event_id(s_val)
        if clean_id != s_val:
            return clean_id, [{"path": where, "value_fingerprint": payload_fingerprint(s_val)}]
        return clean_id, []

    key_name = path[-1] if path else key_context
    is_secret = (bool(key_name) and _names_a_secret(key_name)) or (
        is_text
        and (
            _SECRET_VALUE_RE.search(s_val) is not None
            or _AWS_KEY_RE.search(s_val) is not None
            or any(s_val.lower().startswith(ind) for ind in _SENSITIVE_INDICATORS)
        )
    )
    if is_secret:
        return _withheld(where)
    if is_content or (bool(key_context) and is_sensitive_key(key_context)):
        return _fingerprinted(s_val, where)
    if (marker := audit_field_redaction_marker(key_context, val)) is not None:
        return marker, []

    if key_context in _AUDIT_STRUCTURAL_IDENTIFIER_KEYS:
        safe_structural = _sanitize_audit_structural_identifier(key_context, s_val)
        if safe_structural is not None:
            return safe_structural, []
        return _fingerprinted(s_val, where)

    # Untrusted identifier validation & fingerprinting for non-content identifier scalar fields
    if (
        bool(key_context)
        and not in_content_context
        and not _is_content_bearing_identifier_key(key_context)
        and key_context not in _PRINCIPAL_ID_KEYS
        and _is_identifier_key(key_context)
    ):
        return _sanitize_identifier_scalar(val, s_val, key_context, where)

    if is_text:
        return _sanitize_text_by_key(s_val, key_context, where, in_content_context)
    return val, []


def _sanitize_envelope_shaped(val: dict[Any, Any], where: str) -> tuple[Any, list[dict[str, object]]]:
    """A mapping holding only value_fingerprint and char_count."""
    if is_valid_redaction_envelope(val):
        return {"value_fingerprint": val["value_fingerprint"], "char_count": val["char_count"]}, []
    fp = payload_fingerprint(val)
    char_count = len(json.dumps(val, sort_keys=True, ensure_ascii=False, default=str))
    return {"value_fingerprint": fp, "char_count": char_count}, [{"path": where, "value_fingerprint": fp}]


def _sanitize_mapping(
    val: dict[Any, Any],
    key_context: str,
    path: tuple[str, ...],
    in_content_context: bool,
    depth: int,
) -> tuple[Any, list[dict[str, object]]]:
    if "value_fingerprint" in val and set(val.keys()) <= {"value_fingerprint", "char_count"}:
        return _sanitize_envelope_shaped(val, _redaction_path(path, key_context))
    sanitized: dict[str, Any] = {}
    redactions: list[dict[str, object]] = []
    digest_collisions: set[str] = set()
    for k, v in val.items():
        key = str(k)
        child_path = (*path, key)
        where = ".".join(child_path)
        if is_sensitive_key(key):
            redaction_entry: dict[str, object] = {"path": where}
            if _names_a_secret(key) or (isinstance(v, str) and (_SECRET_VALUE_RE.search(v) or _AWS_KEY_RE.search(v))):
                redaction_entry["redacted"] = True
            else:
                redaction_entry["value_fingerprint"] = payload_fingerprint(v)
            redactions.append(redaction_entry)
            continue

        if _is_error_key(key):
            if not in_content_context and (marker := audit_field_redaction_marker(key, v)) is not None:
                sanitized[key] = marker
                continue
            default_t = "RollbackError" if "rollback" in key else "RuntimeError"
            sanitized[key] = format_redacted_error(v, default_type=default_t)
            if isinstance(v, str) and is_trusted_error_value(v) and "[fingerprint:" in v:
                fp = v.split("[fingerprint:")[1].split("]")[0]
            else:
                fp = _error_digest(str(v))
                redactions.append({"path": where, "value_fingerprint": fp})
            sanitized[f"{key}_fingerprint"] = fp
            continue

        if _is_digest_key(key):
            if isinstance(v, str) and (v == "[REDACTED]" or is_canonical_digest_or_fingerprint(v, key_context=key)):
                sanitized[key] = v
            elif isinstance(v, (list, tuple)) and all(
                isinstance(x, str) and is_canonical_digest_or_fingerprint(x, key_context=key) for x in v
            ):
                sanitized[key] = list(v)
            elif v is None:
                sanitized[key] = None
            else:
                fallback_key = f"{key}_fingerprint"
                if fallback_key in val:
                    digest_collisions.add(fallback_key)
                    redactions.append({"path": where, "redacted": True})
                else:
                    fp = _error_digest(str(v))
                    sanitized[fallback_key] = fp
                    redactions.append({"path": where, "value_fingerprint": fp})
            continue

        child_in_content = in_content_context or _opens_content_context(key)

        if (
            not child_in_content
            and not isinstance(v, (list, tuple, set, dict))
            and key in _IDENTIFIER_KEYS
        ):
            if v is None or is_opaque_structural_identifier(v, key):
                sanitized[key] = v
                continue
            fp = payload_fingerprint(v)
            s_v = str(v)
            if key in ("document_id", "trash_id") or ("/" in s_v or "\\" in s_v or _is_path_like(s_v)):
                sanitized[key] = {"value_fingerprint": fp, "char_count": len(s_v)}
                redactions.append({"path": where, "value_fingerprint": fp})
                continue
            clean_id = _identifier_fingerprint(_identifier_prefix_for_key(key), fp)
            sanitized[key] = clean_id
            if isinstance(v, str) and clean_id != v:
                redactions.append({"path": where, "value_fingerprint": fp})
            continue

        child, child_redactions = sanitize_with_redactions(
            v,
            key_context=key,
            path=child_path,
            in_content_context=child_in_content,
            _depth=depth + 1,
        )
        sanitized[key] = child
        redactions.extend(child_redactions)
    for key in digest_collisions:
        sanitized[key] = "[REDACTED]"
    return sanitized, redactions


def _ordered_set_items(val: set[Any]) -> list[Any]:
    try:
        return sorted(val)
    except TypeError:
        return sorted(val, key=str)


def _sanitize_items(
    items: Any,
    key_context: str,
    path: tuple[str, ...],
    in_content_context: bool,
    depth: int,
) -> tuple[list[Any], list[dict[str, object]]]:
    sanitized_items: list[Any] = []
    redactions: list[dict[str, object]] = []
    for index, item in enumerate(items):
        child, child_redactions = sanitize_with_redactions(
            item,
            key_context=key_context,
            path=(*path, str(index)),
            in_content_context=in_content_context,
            _depth=depth + 1,
        )
        sanitized_items.append(child)
        redactions.extend(child_redactions)
    return sanitized_items, redactions


def _sanitize_dataclass(
    val: Any, path: tuple[str, ...], in_content_context: bool, depth: int
) -> tuple[dict[str, Any], list[dict[str, object]]]:
    sanitized_fields: dict[str, Any] = {}
    redactions: list[dict[str, object]] = []
    for field_info in dataclasses.fields(val):
        key = field_info.name
        child, child_redactions = sanitize_with_redactions(
            getattr(val, key),
            key_context=key,
            path=(*path, key),
            in_content_context=in_content_context or is_content_container_key(key),
            _depth=depth + 1,
        )
        sanitized_fields[key] = child
        redactions.extend(child_redactions)
    return sanitized_fields, redactions


def _sanitize_exception(val: BaseException, key_context: str, where: str) -> tuple[str, list[dict[str, object]]]:
    default_t = "RollbackError" if "rollback" in key_context else "RuntimeError"
    formatted = format_redacted_error(val, default_type=default_t)
    try:
        error_text = str(val)
    except Exception:
        error_text = type(val).__name__
    return formatted, [{"path": where, "value_fingerprint": _error_digest(error_text)}]


def sanitize_with_redactions(
    val: Any,
    *,
    key_context: str = "",
    path: tuple[str, ...] = (),
    in_content_context: bool = False,
    _depth: int = 0,
) -> tuple[Any, list[dict[str, object]]]:
    """Return an audit-safe copy of ``val`` and a record of what was withheld.

    A scalar is decided by its key (see _sanitize_scalar), a mapping key by
    key (see _sanitize_mapping); sequences, sets and dataclasses are walked,
    nesting past _MAX_SANITIZE_DEPTH is withheld, an exception becomes a
    redacted error, and any other leaf is kept only as a fingerprint.
    """
    if isinstance(val, (str, bytes, bytearray, memoryview, int, float, bool)):
        return _sanitize_scalar(val, key_context, path, in_content_context)

    where = _redaction_path(path, key_context)
    if _depth >= _MAX_SANITIZE_DEPTH:
        # Nesting this deep is not a payload shape the engine writes; the
        # subtree is withheld instead of walked without bound.
        return _withheld(where)

    if isinstance(val, dict):
        return _sanitize_mapping(val, key_context, path, in_content_context, _depth)
    if isinstance(val, (list, tuple, set)):
        items, redactions = _sanitize_items(
            _ordered_set_items(val) if isinstance(val, set) else val,
            key_context,
            path,
            in_content_context,
            _depth,
        )
        if isinstance(val, list):
            return items, redactions
        if isinstance(val, tuple):
            return tuple(items), redactions
        try:
            return set(items), redactions
        except TypeError:
            return items, redactions
    if dataclasses.is_dataclass(val) and not isinstance(val, type):
        return _sanitize_dataclass(val, path, in_content_context, _depth)
    if val is None:
        return None, []
    if isinstance(val, BaseException):
        return _sanitize_exception(val, key_context, where)
    # Default-deny for any other leaf (a path, an arbitrary object): it is
    # kept only as a fingerprint, never passed through as given.
    try:
        leaf_text = str(val)
    except Exception:
        leaf_text = type(val).__name__
    return _fingerprinted(leaf_text, where)


def redact_decision_reason_fields(
    val: Any,
    *,
    path: tuple[str, ...] = (),
) -> tuple[Any, list[dict[str, object]]]:
    if isinstance(val, dict):
        sanitized: dict[str, Any] = {}
        redactions: list[dict[str, object]] = []
        for key, child in val.items():
            child_path = (*path, str(key))
            if key == "reason" and isinstance(child, str):
                # Canonical reason codes are a closed vocabulary that
                # recovery and support lookups match on; only free-form
                # decision prose carries caller content.
                if is_allowlisted_reason_code(child):
                    sanitized[key] = child
                    continue
                sanitized[key], reason_redactions = _fingerprinted(child, ".".join(child_path))
                redactions.extend(reason_redactions)
                continue
            sanitized_child, child_redactions = redact_decision_reason_fields(
                child,
                path=child_path,
            )
            sanitized[key] = sanitized_child
            redactions.extend(child_redactions)
        return sanitized, redactions
    if isinstance(val, (list, tuple, set)):
        items: list[Any] = []
        redactions = []
        for index, child in enumerate(_ordered_set_items(val) if isinstance(val, set) else val):
            sanitized_child, child_redactions = redact_decision_reason_fields(
                child,
                path=(*path, str(index)),
            )
            items.append(sanitized_child)
            redactions.extend(child_redactions)
        if isinstance(val, list):
            return items, redactions
        return (tuple(items) if isinstance(val, tuple) else set(items)), redactions
    return val, []


# Public names for the key rules and secret shapes that writers outside the
# audit package apply. They are the same objects as the module's own names,
# so a caller that takes the public name gets exactly the rule the sanitizer
# applies.
SECRET_VALUE_RE = _SECRET_VALUE_RE
AWS_KEY_RE = _AWS_KEY_RE
SENSITIVE_INDICATORS = _SENSITIVE_INDICATORS
TRUSTED_DIGEST_FINGERPRINT_KEYS = _TRUSTED_DIGEST_FINGERPRINT_KEYS
identifier_prefix_for_key = _identifier_prefix_for_key
is_content_bearing_identifier_key = _is_content_bearing_identifier_key
