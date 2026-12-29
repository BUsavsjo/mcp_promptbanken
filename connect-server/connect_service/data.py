"""RLS-bundna Creator-läsningar för Promptbanken Connect."""

import re
from collections.abc import Mapping
from typing import Any, Protocol
from uuid import UUID

import httpx


class ConnectWriteError(Exception):
    """Ett säkert, användbart fel från Connects skriv-RPC:er.

    kind skiljer orsakerna åt så att klienten kan förklara rätt sak för användaren:
    quota (planens gräns), permission (inloggning/behörighet), validation (fel i
    uppgifterna) eller technical (tillfälligt fel hos Promptbanken).
    """

    def __init__(self, message: str, kind: str = "technical") -> None:
        super().__init__(message)
        self.kind = kind


WRITE_ERROR_TEXT = {
    "quota": "Du har nått gränsen för privata prompts i Free-läget. Arkivera en prompt eller uppgradera kontot.",
    "permission": "Promptbanken kunde inte bekräfta din inloggning eller behörighet. Logga in på nytt i anslutningen och försök igen.",
    "technical": "Promptbanken svarade inte som väntat. Inget har ändrats. Försök igen om en stund.",
    "validation": "Ändringen kunde inte genomföras. Kontrollera uppgifterna och försök igen.",
}


_SEARCH_SYNONYMS = {
    "hr": ("personal", "medarbetare", "rekrytering", "arbetsmiljö", "förändringsledning"),
}


def _haystack(item: Mapping[str, object]) -> str:
    return " ".join(str(item.get(key) or "") for key in ("title", "summary", "category", "use_when")).casefold()


def _word_start(word: str, text: str) -> bool:
    return re.search(rf"\b{re.escape(word)}", text) is not None


def _compound_heads(query: str, items: list[dict[str, object]]) -> dict[str, str]:
    """Första ledet i sammansättningar som katalogen saknar: 'projektledning' ger 'projekt'.

    Bara ord utan en enda träff delas, och bara vid ett helt ord som finns i en titel.
    """
    haystacks = [_haystack(item) for item in items]
    unknown = [
        word
        for word in query.split()
        if len(word) >= 8 and word not in _SEARCH_SYNONYMS and not any(word in text for text in haystacks)
    ]
    titles = {word for item in items for word in re.findall(r"\w+", str(item.get("title") or "").casefold())}
    heads: dict[str, str] = {}
    for word in unknown:
        head = next((word[:end] for end in range(len(word) - 4, 3, -1) if word[:end] in titles), None)
        if head:
            heads[word] = head
    return heads


class HttpClient(Protocol):
    def post(
        self,
        path: str,
        *,
        headers: Mapping[str, str],
        json: Mapping[str, object],
    ) -> Any:
        """Utför ett POST-anrop mot Supabase REST API."""


UNPUBLISHED_NOTE = (
    "Originalet är inte längre publicerat i Promptbanken, så innehållet kan inte hämtas. Säg det till användaren och "
    "erbjud att sluta följa det. Inget annat i biblioteket påverkas."
)


def _timestamp(value: object):
    from datetime import datetime

    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


class SupabaseConnectRepository:
    """Läser Creator-data med anroparens OAuth-token; ingen service-nyckel används."""

    def __init__(
        self,
        *,
        supabase_url: str,
        publishable_key: str,
        http_client: HttpClient | None = None,
    ) -> None:
        self._http_client = http_client or httpx.Client(base_url=supabase_url.rstrip("/"), timeout=10.0)
        self._publishable_key = publishable_key

    def list_library(
        self, *, access_token: str, kind: str = "all", limit: int = 50
    ) -> list[Mapping[str, object]]:
        if kind not in {"all", "prompt", "package"} or not 1 <= limit <= 100:
            raise ValueError("Ogiltiga biblioteksargument.")

        entries: list[Mapping[str, object]] = []
        if kind in {"all", "prompt"}:
            for function_name in ("list_my_creator_prompts", "list_my_library_prompts"):
                entries.extend(
                    self._library_entry(row, "prompt")
                    for row in self._rpc(access_token, function_name)
                    if row.get("status") != "archived"
                )
        if kind in {"all", "package"}:
            entries.extend(
                self._library_entry(row, "package")
                for row in self._rpc(access_token, "list_my_creator_package_drafts")
                if row.get("status") != "archived"
            )

        if any(entry.get("is_library_reference") for entry in entries):
            statuses = {
                str(row.get("library_item_id")): row
                for row in self._rpc(access_token, "list_my_followed_catalog_items")
            }
            entries = [self._with_follow_status(entry, statuses.get(str(entry.get("id")))) for entry in entries]

        return sorted(entries, key=lambda item: str(item.get("updated_at", "")), reverse=True)[:limit]

    @staticmethod
    def _with_follow_status(entry: Mapping[str, object], status: Mapping[str, object] | None) -> Mapping[str, object]:
        if not entry.get("is_library_reference") or status is None:
            return entry
        result = dict(entry)
        if status.get("catalog_status") != "published":
            result["follow_status"] = "unpublished"
            result["note"] = UNPUBLISHED_NOTE
            return result
        result["follow_status"] = "following"
        updated, followed = _timestamp(status.get("catalog_updated_at")), _timestamp(status.get("followed_at"))
        if updated is not None and followed is not None and updated > followed:
            result["updated_since_followed"] = True
            result["note"] = "Originalet har ändrats sedan användaren började följa det. Användaren får alltid den senaste versionen."
        return result

    def get_library_prompt(
        self, *, access_token: str, prompt_id: str
    ) -> Mapping[str, object] | None:
        if not self._is_uuid(prompt_id):
            return None

        rows = self._rpc(
            access_token,
            "get_my_connect_library_prompt",
            {"p_content_item_id": prompt_id},
        )
        if not rows:
            return None

        prompt = self._prompt_payload(rows[0])
        if not prompt["is_library_reference"]:
            return prompt

        live_rows = self._rpc(
            access_token,
            "get_referenced_library_prompt",
            {"p_content_item_id": prompt_id, "p_context_keys": ["generell"]},
        )
        if not live_rows:
            return {**prompt, "content": None, "follow_status": "unpublished", "note": UNPUBLISHED_NOTE}
        live = live_rows[0]
        prompt.update(
            {
                "title": live.get("title"),
                "summary": live.get("summary"),
                "content": live.get("prompt_text"),
                "area": live.get("area"),
                "risk_level": live.get("risk_level"),
                "security_examples": live.get("security_examples"),
            }
        )
        return prompt

    def list_packages(self, *, access_token: str, limit: int = 50) -> list[Mapping[str, object]]:
        if not 1 <= limit <= 100:
            raise ValueError("Ogiltigt gränsvärde.")
        packages = [
            self._package_summary(row)
            for row in self._rpc(access_token, "list_my_creator_package_drafts")
            if row.get("status") != "archived"
        ]
        return packages[:limit]

    def get_package(self, *, access_token: str, package_id: str) -> Mapping[str, object] | None:
        if not self._is_uuid(package_id):
            return None
        package_rows = self._rpc(access_token, "list_my_creator_package_drafts")
        package = next((row for row in package_rows if str(row.get("id")) == package_id), None)
        if package is None:
            return None

        result = self._package_summary(package)
        if bool(package.get("is_library_reference", False)):
            live_rows = self._rpc(
                access_token,
                "get_referenced_library_package",
                {"p_draft_id": package_id, "p_context_keys": ["generell"]},
            )
            if not live_rows:
                return None
            first = live_rows[0]
            result.update(
                {
                    "title": first.get("title"),
                    "summary": first.get("summary"),
                    "package_type": first.get("package_type"),
                    "intro_text": first.get("intro_text"),
                    "items": [
                        {
                            "position": row.get("item_sort_order"),
                            "title": row.get("item_title"),
                            "summary": row.get("item_summary"),
                            "content": row.get("item_prompt_text"),
                        }
                        for row in sorted(live_rows, key=lambda row: int(row.get("item_sort_order", 0)))
                    ],
                }
            )
            return result

        item_rows = self._rpc(access_token, "list_creator_package_draft_items", {"p_draft_id": package_id})
        items: list[Mapping[str, object]] = []
        for item in sorted(item_rows, key=lambda row: int(row.get("position", 0))):
            prompt = self.get_library_prompt(access_token=access_token, prompt_id=str(item.get("content_item_id", "")))
            if prompt is None:
                return None
            items.append({"position": item.get("position"), **prompt})
        result["items"] = items
        return result

    def list_shares(
        self, *, access_token: str, include_inactive: bool = False
    ) -> list[Mapping[str, object]]:
        shares = self._rpc(access_token, "list_my_creator_shares")
        if include_inactive:
            return shares
        return [share for share in shares if bool(share.get("is_active", False))]

    def create_my_prompt(
        self,
        *,
        access_token: str,
        title: str,
        content: str,
        summary: str | None,
        category: str | None,
        request_id: str,
    ) -> Mapping[str, object]:
        return self._rpc_object(
            access_token,
            "connect_create_my_prompt",
            {
                "p_title": title,
                "p_content": content,
                "p_summary": summary,
                "p_category": category,
                "p_confirmed": True,
                "p_request_id": request_id,
            },
        )

    def search_open_catalog(
        self,
        *,
        access_token: str,
        query: str,
        kind: str,
        category: str | None,
        limit: int,
        cursor: int,
    ) -> Mapping[str, object]:
        candidates: list[dict[str, object]] = []
        normalized_query = query.strip().casefold()
        normalized_category = category.strip().casefold() if isinstance(category, str) and category.strip() else None
        if kind in {"all", "prompt"}:
            for row in self._rpc(access_token, "list_published_prompts", {"p_context_keys": ["generell"]}):
                item = {"id": str(row["id"]), "kind": "prompt", "slug": row.get("slug"), "title": row.get("title"), "summary": row.get("summary"), "category": row.get("area"), "access": "free"}
                candidates.append(item)
        if kind in {"all", "package"}:
            for row in self._rpc(access_token, "list_published_packages", {"p_context_keys": ["generell"]}):
                item = {"id": str(row["id"]), "kind": "package", "slug": row.get("slug"), "title": row.get("title"), "summary": row.get("summary"), "category": row.get("area"), "package_type": row.get("package_type"), "access": "free"}
                candidates.append(item)
        if kind in {"all", "skill", "bundle"} and normalized_category is None:
            wanted = {"skill", "bundle"} if kind == "all" else {kind}
            for row in self._rpc(access_token, "list_catalog_products"):
                if row.get("kind") not in wanted or not row.get("distribution_allowed", True):
                    continue
                candidates.append(self._product_item(row))
        compounds = _compound_heads(normalized_query, candidates)
        scores: dict[str, int] = {}
        items: list[dict[str, object]] = []
        for item in candidates:
            score = self._catalog_score(item, normalized_query, normalized_category, compounds)
            if score:
                scores[str(item["id"])] = score
                items.append(item)
        # Flest matchande ord först, sedan alfabetiskt, så att flerordsfrågor ger träffar.
        items.sort(key=lambda item: (-scores[item["id"]], str(item.get("title") or "").casefold(), str(item["id"])))
        page = items[cursor : cursor + limit]
        next_cursor = str(cursor + limit) if cursor + limit < len(items) else None
        return {"items": page, "next_cursor": next_cursor}

    def list_connect_documents(self, *, access_token: str, categories: set[str]) -> list[Mapping[str, object]]:
        """Egna Creator-prompter i Connects personliga kategorier, med innehåll."""
        return [
            {"id": str(row["id"]), "category": row.get("category"), "content": row.get("content"), "updated_at": row.get("updated_at")}
            for row in self._rpc(access_token, "list_my_creator_prompts")
            if row.get("category") in categories and row.get("status") != "archived"
        ]

    def get_open_item(self, *, access_token: str, kind: str, ref: str) -> Mapping[str, object] | None:
        """Läser publicerat Open-innehåll med text, motsvarande Opens get_template och list_package_prompts."""
        if kind == "prompt":
            for row in self._rpc(access_token, "list_published_prompts", {"p_context_keys": ["generell"]}):
                if ref in {str(row.get("id")), str(row.get("slug"))}:
                    return {
                        "kind": "prompt",
                        "id": str(row["id"]),
                        "slug": row.get("slug"),
                        "title": row.get("title"),
                        "summary": row.get("summary"),
                        "prompt_text": row.get("prompt_text"),
                        "example_input": row.get("example_input"),
                        "risk_level": row.get("risk_level"),
                        "output_format": row.get("output_format"),
                    }
            return None
        if kind == "package":
            slug = ref
            if self._is_uuid(ref):
                match = next(
                    (row for row in self._rpc(access_token, "list_published_packages", {"p_context_keys": ["generell"]}) if str(row.get("id")) == ref),
                    None,
                )
                if match is None:
                    return None
                slug = str(match.get("slug"))
            rows = self._rpc(access_token, "list_published_package_prompts", {"p_package_slug": slug, "p_context_keys": ["generell"]})
            if not rows:
                return None
            return {
                "kind": "package",
                "slug": slug,
                "steps": [
                    {
                        "position": row.get("sort_order"),
                        "prompt_id": str(row.get("prompt_id")),
                        "title": row.get("step_title") or row.get("title"),
                        "intro": row.get("step_intro"),
                        "required": row.get("is_required"),
                        "prompt_text": row.get("prompt_text"),
                    }
                    for row in sorted(rows, key=lambda row: int(row.get("sort_order") or 0))
                ],
            }
        raise ValueError("Okänd typ.")

    def update_my_prompt(self, *, access_token: str, prompt_id: str, title: str, content: str, summary: str | None, category: str | None, request_id: str) -> Mapping[str, object]:
        return self._connect_write(access_token, "connect_update_my_prompt", {"p_content_item_id": prompt_id, "p_title": title, "p_content": content, "p_summary": summary, "p_category": category, "p_request_id": request_id})

    def archive_my_prompt(self, *, access_token: str, prompt_id: str, request_id: str) -> Mapping[str, object]:
        return self._connect_write(access_token, "connect_archive_my_prompt", {"p_content_item_id": prompt_id, "p_request_id": request_id})

    def save_my_package(self, *, access_token: str, package_id: str | None, title: str, summary: str | None, package_type: str, request_id: str) -> Mapping[str, object]:
        return self._connect_write(access_token, "connect_save_my_package", {"p_draft_id": package_id, "p_title": title, "p_summary": summary, "p_package_type": package_type, "p_request_id": request_id})

    def set_package_prompts(self, *, access_token: str, package_id: str, prompt_ids: list[str], request_id: str) -> Mapping[str, object]:
        return self._connect_write(access_token, "connect_set_package_prompts", {"p_draft_id": package_id, "p_prompt_ids": prompt_ids, "p_request_id": request_id})

    def archive_my_package(self, *, access_token: str, package_id: str, request_id: str) -> Mapping[str, object]:
        return self._connect_write(access_token, "connect_archive_my_package", {"p_draft_id": package_id, "p_request_id": request_id})

    def add_open_prompt_to_library(self, *, access_token: str, prompt_id: str, request_id: str) -> Mapping[str, object]:
        return self._connect_write(access_token, "connect_add_catalog_prompt_to_library", {"p_prompt_id": prompt_id, "p_request_id": request_id})

    def copy_open_prompt_to_library(self, *, access_token: str, prompt_id: str, request_id: str) -> Mapping[str, object]:
        """Egen, redigerbar kopia med spårbar källa (source_template_id). Originalet påverkas inte."""
        row = self._rpc_object(access_token, "copy_published_prompt_to_valvet", {"p_prompt_id": prompt_id, "p_context_keys": ["generell"]})
        return {"id": row.get("id"), "title": row.get("title"), "status": row.get("status"), "source_prompt_id": row.get("source_template_id"), "is_library_reference": False}

    def add_open_package_to_library(self, *, access_token: str, package_id: str, request_id: str) -> Mapping[str, object]:
        return self._connect_write(access_token, "connect_add_catalog_package_to_library", {"p_package_id": package_id, "p_request_id": request_id})

    def create_my_share(self, *, access_token: str, subject_type: str, subject_id: str, pin_version: bool, expires_at: str | None, label: str | None, request_id: str) -> Mapping[str, object]:
        return self._connect_write(access_token, "connect_create_my_share", {"p_subject_type": subject_type, "p_subject_id": subject_id, "p_pin_version": pin_version, "p_expires_at": expires_at, "p_label": label, "p_request_id": request_id})

    def revoke_my_share(self, *, access_token: str, share_id: str, request_id: str) -> Mapping[str, object]:
        return self._connect_write(access_token, "connect_revoke_my_share", {"p_share_id": share_id, "p_request_id": request_id})

    def extend_my_share(self, *, access_token: str, share_id: str, expires_at: str, request_id: str) -> Mapping[str, object]:
        return self._connect_write(access_token, "connect_extend_my_share", {"p_share_id": share_id, "p_expires_at": expires_at, "p_request_id": request_id})

    # ------------------------------------------------------------ egna skills

    def list_my_skills(self, *, access_token: str) -> list[Mapping[str, object]]:
        return self._rpc(access_token, "list_my_skills")

    def get_my_skill(
        self,
        *,
        access_token: str,
        skill_id: str | None = None,
        slug: str | None = None,
        version: int | None = None,
        file_path: str | None = None,
        include_files: bool = True,
    ) -> Mapping[str, object] | None:
        """Läser en egen skill. None betyder att den inte finns eller inte tillhör användaren."""
        payload: dict[str, object] = {"p_include_files": include_files}
        if skill_id is not None:
            payload["p_skill_id"] = skill_id
        if slug is not None:
            payload["p_slug"] = slug
        if version is not None:
            payload["p_version"] = version
        if file_path is not None:
            payload["p_file_path"] = file_path
        try:
            return self._rpc_object(access_token, "get_my_skill", payload)
        except ConnectWriteError as error:
            if error.kind == "validation":
                return None
            raise

    def list_my_skill_versions(self, *, access_token: str, skill_id: str) -> list[Mapping[str, object]]:
        return self._rpc(access_token, "list_my_skill_versions", {"p_skill_id": skill_id})

    def validate_my_skill(
        self, *, access_token: str, spec: Mapping[str, object], skill_id: str | None = None
    ) -> Mapping[str, object]:
        payload: dict[str, object] = {"p_spec": dict(spec)}
        if skill_id is not None:
            payload["p_skill_id"] = skill_id
        return self._rpc_object(access_token, "validate_my_skill", payload)

    def create_my_skill(self, *, access_token: str, spec: Mapping[str, object], request_id: str) -> Mapping[str, object]:
        return self._connect_write(access_token, "create_my_skill", {"p_spec": dict(spec), "p_request_id": request_id})

    def update_my_skill(
        self,
        *,
        access_token: str,
        skill_id: str,
        spec: Mapping[str, object],
        expected_version: int,
        note: str | None,
        request_id: str,
    ) -> Mapping[str, object]:
        return self._connect_write(
            access_token,
            "update_my_skill",
            {
                "p_skill_id": skill_id,
                "p_spec": dict(spec),
                "p_expected_version": expected_version,
                "p_note": note,
                "p_request_id": request_id,
            },
        )

    def set_my_skill_active(self, *, access_token: str, skill_id: str, active: bool, request_id: str) -> Mapping[str, object]:
        return self._connect_write(
            access_token, "set_my_skill_active", {"p_skill_id": skill_id, "p_active": active, "p_request_id": request_id}
        )

    # ------------------------------------------------------------ inskick och katalog

    # ------------------------------------------------------------ bundles

    def list_my_bundles(self, *, access_token: str) -> list[Mapping[str, object]]:
        return self._rpc(access_token, "list_my_bundles")

    def list_my_bundleable_products(self, *, access_token: str) -> list[Mapping[str, object]]:
        return self._rpc(access_token, "list_my_bundleable_products")

    def get_my_bundle(self, *, access_token: str, bundle_id: str) -> Mapping[str, object] | None:
        try:
            return self._rpc_object(access_token, "get_my_bundle", {"p_bundle_id": bundle_id})
        except ConnectWriteError as error:
            if error.kind == "validation":
                return None
            raise

    def create_my_bundle(self, *, access_token: str, title: str, summary: str | None, request_id: str) -> Mapping[str, object]:
        return self._connect_write(access_token, "create_my_bundle", {"p_title": title, "p_summary": summary, "p_request_id": request_id})

    def update_my_bundle(self, *, access_token: str, bundle_id: str, title: str, summary: str | None, request_id: str) -> Mapping[str, object]:
        return self._connect_write(access_token, "update_my_bundle", {"p_bundle_id": bundle_id, "p_title": title, "p_summary": summary, "p_request_id": request_id})

    def set_my_bundle_items(self, *, access_token: str, bundle_id: str, items: list[Mapping[str, object]], request_id: str) -> Mapping[str, object]:
        return self._connect_write(access_token, "set_my_bundle_items", {"p_bundle_id": bundle_id, "p_items": list(items), "p_request_id": request_id})

    def list_published_bundles(self, *, access_token: str) -> list[Mapping[str, object]]:
        return self._rpc(access_token, "list_published_bundles")

    def get_published_bundle(self, *, access_token: str, slug: str, version: int | None = None) -> Mapping[str, object] | None:
        payload: dict[str, object] = {"p_slug": slug}
        if version is not None:
            payload["p_version"] = version
        try:
            return self._rpc_object(access_token, "get_published_bundle", payload)
        except ConnectWriteError as error:
            if error.kind == "validation":
                return None
            raise

    def submit_to_promptbanken(self, *, access_token: str, kind: str, product_id: str, consent_distribution: bool, rights_attested: bool, request_id: str) -> Mapping[str, object]:
        return self._connect_write(
            access_token,
            "submit_to_promptbanken",
            {"p_kind": kind, "p_id": product_id, "p_consent_distribution": consent_distribution,
             "p_rights_attested": rights_attested, "p_request_id": request_id},
        )

    def list_my_submissions(self, *, access_token: str, kind: str | None = None, product_id: str | None = None) -> list[Mapping[str, object]]:
        payload: dict[str, object] = {}
        if kind:
            payload["p_kind"] = kind
        if product_id:
            payload["p_id"] = product_id
        return self._rpc(access_token, "list_my_submissions", payload)

    def withdraw_my_submission(self, *, access_token: str, submission_id: str, request_id: str) -> Mapping[str, object]:
        return self._connect_write(access_token, "withdraw_my_submission", {"p_submission_id": submission_id, "p_request_id": request_id})

    def submit_my_skill(self, *, access_token: str, skill_id: str, consent_distribution: bool, rights_attested: bool, request_id: str) -> Mapping[str, object]:
        return self._connect_write(
            access_token,
            "submit_my_skill",
            {"p_skill_id": skill_id, "p_consent_distribution": consent_distribution, "p_rights_attested": rights_attested, "p_request_id": request_id},
        )

    def withdraw_my_skill_submission(self, *, access_token: str, submission_id: str, request_id: str) -> Mapping[str, object]:
        return self._connect_write(access_token, "withdraw_my_skill_submission", {"p_submission_id": submission_id, "p_request_id": request_id})

    def list_my_skill_submissions(self, *, access_token: str, skill_id: str | None = None) -> list[Mapping[str, object]]:
        return self._rpc(access_token, "list_my_skill_submissions", {"p_skill_id": skill_id} if skill_id else {})

    def list_published_skills(self, *, access_token: str) -> list[Mapping[str, object]]:
        return self._rpc(access_token, "list_published_skills")

    def get_published_skill(self, *, access_token: str, slug: str, version: int | None = None, file_path: str | None = None) -> Mapping[str, object] | None:
        payload: dict[str, object] = {"p_slug": slug}
        if version is not None:
            payload["p_version"] = version
        if file_path is not None:
            payload["p_file_path"] = file_path
        try:
            return self._rpc_object(access_token, "get_published_skill", payload)
        except ConnectWriteError as error:
            if error.kind == "validation":
                return None
            raise

    def _rpc(
        self,
        access_token: str,
        function_name: str,
        payload: Mapping[str, object] | None = None,
    ) -> list[Mapping[str, object]]:
        response = self._http_client.post(
            f"/rest/v1/rpc/{function_name}",
            headers={
                "apikey": self._publishable_key,
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
            },
            json=dict(payload or {}),
        )
        response.raise_for_status()
        result = response.json()
        if not isinstance(result, list):
            raise ValueError("Supabase returnerade ett oväntat svar.")
        return [row for row in result if isinstance(row, Mapping)]

    def _rpc_object(
        self,
        access_token: str,
        function_name: str,
        payload: Mapping[str, object],
    ) -> Mapping[str, object]:
        try:
            response = self._http_client.post(
                f"/rest/v1/rpc/{function_name}",
                headers={
                    "apikey": self._publishable_key,
                    "Authorization": f"Bearer {access_token}",
                    "Content-Type": "application/json",
                },
                json=dict(payload),
            )
        except httpx.TransportError as error:
            raise ConnectWriteError(WRITE_ERROR_TEXT["technical"], kind="technical") from error
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as error:
            message, kind = self._write_error(error)
            raise ConnectWriteError(message, kind=kind) from error
        result = response.json()
        if not isinstance(result, Mapping):
            raise ConnectWriteError(WRITE_ERROR_TEXT["technical"], kind="technical")
        return result

    def _connect_write(self, access_token: str, function_name: str, payload: Mapping[str, object]) -> Mapping[str, object]:
        return self._rpc_object(access_token, function_name, {**payload, "p_confirmed": True})

    @staticmethod
    def _write_error_message(error: httpx.HTTPStatusError) -> str:
        return SupabaseConnectRepository._write_error(error)[0]

    @staticmethod
    def _write_error(error: httpx.HTTPStatusError) -> tuple[str, str]:
        """Översätter fel till (meddelande, kind) utan att läcka databasdetaljer."""
        try:
            payload = error.response.json()
        except (ValueError, AttributeError):
            payload = {}
        message = payload.get("message") if isinstance(payload, Mapping) else None
        code = payload.get("code") if isinstance(payload, Mapping) else None
        status = getattr(error.response, "status_code", 0)
        if isinstance(message, str) and "egna skills" in message:
            return (
                message.rstrip(".") + ". Inaktiverade skills räknas också. Förbättra en befintlig skill i stället, "
                "eller uppgradera kontot.",
                "quota",
            )
        if isinstance(message, str) and message.startswith("Versionskonflikt"):
            return message, "conflict"
        # Kvottexter från 20261111230000_connect_personal_quota (körd på DEV).
        if isinstance(message, str) and "egna arbetssätt" in message:
            return (
                message.rstrip(".") + ". Ta bort ett arbetssätt du inte använder och försök igen. "
                "Avstängda arbetssätt räknas också.",
                "quota",
            )
        if isinstance(message, str) and "redan en arbetsprofil" in message:
            return WRITE_ERROR_TEXT["technical"], "technical"
        if isinstance(message, str) and "nått gränsen" in message:
            return WRITE_ERROR_TEXT["quota"], "quota"
        if status in {401, 403} or code in {"42501", "PGRST301", "PGRST302"}:
            return WRITE_ERROR_TEXT["permission"], "permission"
        if isinstance(message, str) and message.startswith("Open-referenser är skrivskyddade."):
            return message, "validation"
        # Egna RAISE EXCEPTION i Promptbankens funktioner (P0001) är skrivna för
        # användare och avslöjar inga tabellnamn; allt annat hålls generellt.
        if code == "P0001" and isinstance(message, str) and message.startswith("Skillen kunde inte sparas") and len(message) <= 4000:
            return message, "validation"
        if code == "P0001" and isinstance(message, str) and 0 < len(message) <= 300:
            return message, "validation"
        if status >= 500 or status == 0:
            return WRITE_ERROR_TEXT["technical"], "technical"
        return WRITE_ERROR_TEXT["validation"], "validation"

    @staticmethod
    def _matches_catalog_item(item: Mapping[str, object], query: str, category: str | None) -> bool:
        return SupabaseConnectRepository._catalog_score(item, query, category, {}) > 0

    @staticmethod
    def _product_item(row: Mapping[str, object]) -> dict[str, object]:
        """Skill eller bundle i sökresultatet: bara publik metadata, aldrig instruktioner."""
        kind = str(row.get("kind"))
        slug = str(row.get("slug"))
        offer = row.get("offer") if isinstance(row.get("offer"), Mapping) else {}
        access = {"free": "free", "owned": "owned", "locked": "paid"}.get(str(row.get("access")), "paid")
        item: dict[str, object] = {
            "id": f"katalog:{slug}" if kind == "skill" else slug,
            "kind": kind,
            "slug": slug,
            "title": row.get("name"),
            "summary": row.get("summary"),
            "category": None,
            "use_when": row.get("use_when"),
            "creator": row.get("creator_display_name"),
            "version": row.get("version"),
            "access": access,
        }
        if offer.get("access_model") == "paid":
            ore = offer.get("price_amount_ore")
            item["price_sek"] = (int(ore) / 100) if isinstance(ore, int) else None
            item["price_is_fictive"] = bool(offer.get("fictive", True))
            item["purchase"] = "Köp finns inte ännu. Priset är ett fiktivt testpris."
        return item

    @staticmethod
    def _catalog_score(
        item: Mapping[str, object], query: str, category: str | None, compounds: Mapping[str, str]
    ) -> int:
        """Antal ord i frågan som träffar titel, sammanfattning eller kategori (0 = ingen träff)."""
        if category is not None and str(item.get("category") or "").casefold() != category:
            return 0
        if not query:
            return 1
        haystack = _haystack(item)
        if query in haystack:
            return len(query.split()) + 1
        score = 0
        for word in query.split():
            terms = _SEARCH_SYNONYMS.get(word, (word,))
            if any(term in haystack for term in terms):
                score += 1
            head = compounds.get(word)
            if head and _word_start(head, haystack):
                # Titeln väger tyngre än sammanfattningen, och ett helt flöde tyngre än ett enskilt steg.
                in_title = _word_start(head, str(item.get("title") or "").casefold())
                score += 1 + in_title + (in_title and item.get("kind") == "package")
        return score

    @staticmethod
    def _is_uuid(value: str) -> bool:
        try:
            UUID(value)
        except (TypeError, ValueError):
            return False
        return True

    @staticmethod
    def _library_entry(row: Mapping[str, object], kind: str) -> Mapping[str, object]:
        return {
            "id": str(row["id"]),
            "kind": kind,
            "title": row.get("title"),
            "summary": row.get("summary"),
            "status": row.get("status"),
            "updated_at": row.get("updated_at"),
            "is_library_reference": bool(row.get("is_library_reference", False)),
        }

    @staticmethod
    def _prompt_payload(row: Mapping[str, object]) -> dict[str, object]:
        payload = {
            "id": str(row["id"]),
            "title": row.get("title"),
            "summary": row.get("summary"),
            "content": row.get("content"),
            "status": row.get("status"),
            "module": row.get("module"),
            "is_library_reference": bool(row.get("is_library_reference", False)),
            "source_prompt_id": row.get("source_prompt_id"),
        }
        if row.get("category") is not None:
            payload["category"] = row.get("category")
        return payload

    @staticmethod
    def _package_summary(row: Mapping[str, object]) -> dict[str, object]:
        return {
            "id": str(row["id"]),
            "title": row.get("title"),
            "summary": row.get("summary"),
            "status": row.get("status"),
            "package_type": row.get("package_type"),
            "is_library_reference": bool(row.get("is_library_reference", False)),
        }
