from collections.abc import Callable
from dataclasses import asdict, dataclass
import os
from pathlib import Path
from typing import Any, Protocol, TypeVar
from dotenv import load_dotenv
import httpx

T = TypeVar("T")


@dataclass(frozen=True)
class AppConfig:
    crm_api_base: str
    crm_api_token: str
    bellhaven_base_url: str
    port: int
    db_path: str


REPO_ROOT = Path(__file__).resolve().parent.parent


def load_config() -> AppConfig:
    load_dotenv(REPO_ROOT / ".env")
    raw_db = os.getenv("DB_PATH", "data/sync.db")
    if raw_db == ":memory:":
        db_path = raw_db
    else:
        db_candidate = Path(raw_db)
        db_path = str(db_candidate if db_candidate.is_absolute() else (REPO_ROOT / db_candidate).resolve())
    return AppConfig(
        crm_api_base=os.getenv(
            "CRM_API_BASE",
            "https://analyst-assessment-production.up.railway.app/api/v1",
        ).rstrip("/"),
        crm_api_token=os.getenv("CRM_API_TOKEN", ""),
        bellhaven_base_url=os.getenv(
            "BELLHAVEN_BASE_URL",
            "https://analyst-assessment-production.up.railway.app",
        ).rstrip("/"),
        port=int(os.getenv("PORT", "8787")),
        db_path=db_path,
    )


@dataclass
class CrmAccount:
    account_id: str
    name: str
    parent_id: str
    parent_name: str
    billing_street: str
    billing_city: str
    billing_state: str
    billing_zip: str
    care_type: str
    status: str
    phone: str
    lifetime_revenue: int | float
    outstanding_ar: int | float
    chow_current_account: str = ""
    duplicate_of_account: str = ""
    note: str = ""
    created_by_candidate: bool = False
    updated_at: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CrmAccount":
        return cls(
            account_id=str(data.get("account_id", "")),
            name=str(data.get("name", "")),
            parent_id=str(data.get("parent_id") or ""),
            parent_name=str(data.get("parent_name") or ""),
            billing_street=str(data.get("billing_street") or ""),
            billing_city=str(data.get("billing_city") or ""),
            billing_state=str(data.get("billing_state") or ""),
            billing_zip=str(data.get("billing_zip") or ""),
            care_type=str(data.get("care_type") or ""),
            status=str(data.get("status") or "Active"),
            phone=str(data.get("phone") or ""),
            lifetime_revenue=data.get("lifetime_revenue") or 0,
            outstanding_ar=data.get("outstanding_ar") or 0,
            chow_current_account=str(data.get("chow_current_account") or ""),
            duplicate_of_account=str(data.get("duplicate_of_account") or ""),
            note=str(data.get("note") or ""),
            created_by_candidate=bool(data.get("created_by_candidate", False)),
            updated_at=str(data.get("updated_at") or ""),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class CrmContact:
    contact_id: str
    account_id: str
    name: str
    title: str
    email: str = ""
    phone: str = ""
    is_active: bool = True
    created_by_candidate: bool = False
    updated_at: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CrmContact":
        return cls(
            contact_id=str(data.get("contact_id", "")),
            account_id=str(data.get("account_id", "")),
            name=str(data.get("name") or ""),
            title=str(data.get("title") or ""),
            email=str(data.get("email") or ""),
            phone=str(data.get("phone") or ""),
            is_active=bool(data.get("is_active", True)),
            created_by_candidate=bool(data.get("created_by_candidate", False)),
            updated_at=str(data.get("updated_at") or ""),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class CrmClient(Protocol):
    def list_accounts(self) -> list[CrmAccount]: ...
    def list_contacts(self) -> list[CrmContact]: ...
    def get_account(self, account_id: str) -> CrmAccount: ...
    def create_account(self, payload: dict[str, Any]) -> CrmAccount: ...
    def update_account(
        self, account_id: str, payload: dict[str, Any]
    ) -> CrmAccount: ...


class HttpCrmClient:
    def __init__(self, api_base: str, token: str) -> None:
        if not token:
            raise ValueError(
                "CRM_API_TOKEN is required. Set it in .env or environment variables."
            )
        self.api_base = api_base.rstrip("/")
        self.token = token

    def _request(
        self, method: str, path: str, body: dict[str, Any] | None = None
    ) -> Any:
        with httpx.Client(
            timeout=15.0,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
            },
        ) as client:
            resp = client.request(method, f"{self.api_base}{path}", json=body)
            if resp.status_code >= 400:
                raise RuntimeError(
                    f"CRM {method} {path} failed ({resp.status_code}): {resp.text}"
                )
            return resp.json()

    def _list_paginated(
        self, resource: str, factory: Callable[[dict[str, Any]], T]
    ) -> list[T]:
        results: list[T] = []
        page = 1
        while True:
            data = self._request("GET", f"/{resource}?page={page}&page_size=100")
            items = [factory(item) for item in data.get("data", [])]
            results.extend(items)
            if len(results) >= int(data.get("total", len(results))) or not items:
                break
            page += 1
        return results

    def list_accounts(self) -> list[CrmAccount]:
        return self._list_paginated("accounts", CrmAccount.from_dict)

    def list_contacts(self) -> list[CrmContact]:
        return self._list_paginated("contacts", CrmContact.from_dict)

    def get_account(self, account_id: str) -> CrmAccount:
        return CrmAccount.from_dict(self._request("GET", f"/accounts/{account_id}"))

    def create_account(self, payload: dict[str, Any]) -> CrmAccount:
        return CrmAccount.from_dict(self._request("POST", "/accounts", payload))

    def update_account(
        self, account_id: str, payload: dict[str, Any]
    ) -> CrmAccount:
        return CrmAccount.from_dict(
            self._request("PATCH", f"/accounts/{account_id}", payload)
        )
