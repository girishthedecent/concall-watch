"""The companies we track, loaded from companies.yaml.

Exchanges identify a company differently: the NSE API by symbol, BSE by scrip code, XBRL by
ISIN, and the NSE RSS feed only by its printed name. The registry answers all four.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


@dataclass(frozen=True, slots=True)
class CompanyRef:
    name: str
    nse_symbol: str
    bse_code: str | None = None
    isin: str | None = None
    sector: str | None = None
    aliases: tuple[str, ...] = field(default_factory=tuple)


_SUFFIX = re.compile(r"\s+(limited|ltd)$")


def normalize_name(name: str) -> str:
    """'Dr. Reddy's Laboratories Limited' and 'Dr Reddys Laboratories Ltd' -> same key."""
    text = name.lower().replace("&", " and ")
    text = re.sub(r"[.,'’`()\-]", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    return _SUFFIX.sub("", text)


class CompanyRegistry:
    def __init__(self, companies: list[CompanyRef]) -> None:
        self.companies = companies
        self._by_symbol = {c.nse_symbol.upper(): c for c in companies}
        self._by_bse = {c.bse_code: c for c in companies if c.bse_code}
        self._by_isin = {c.isin.upper(): c for c in companies if c.isin}
        self._by_name: dict[str, CompanyRef] = {}
        for c in companies:
            for n in (c.name, *c.aliases):
                self._by_name[normalize_name(n)] = c

    @classmethod
    def load(cls, path: Path) -> CompanyRegistry:
        data: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        companies = [
            CompanyRef(
                name=row["name"],
                nse_symbol=str(row["nse_symbol"]),
                bse_code=str(row["bse_code"]) if row.get("bse_code") else None,
                isin=row.get("isin"),
                sector=row.get("sector"),
                aliases=tuple(row.get("aliases") or ()),
            )
            for row in data.get("companies", [])
        ]
        return cls(companies)

    def __iter__(self):  # type: ignore[no-untyped-def]
        return iter(self.companies)

    def __len__(self) -> int:
        return len(self.companies)

    def by_symbol(self, symbol: str | None) -> CompanyRef | None:
        return self._by_symbol.get(symbol.strip().upper()) if symbol else None

    def by_bse_code(self, code: str | int | None) -> CompanyRef | None:
        return self._by_bse.get(str(code).strip()) if code is not None else None

    def by_isin(self, isin: str | None) -> CompanyRef | None:
        return self._by_isin.get(isin.strip().upper()) if isin else None

    def match_name(self, name: str | None) -> CompanyRef | None:
        return self._by_name.get(normalize_name(name)) if name else None
