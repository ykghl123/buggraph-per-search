"""Shared candidate, evidence, and verification models for bugsearch.

The pipeline still accepts the legacy mapping-shaped candidate interface.  The
models below make the semantic state explicit without changing the report JSON
or the existing ranking algorithms.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field, fields, replace
from enum import Enum
import hashlib
import json
from typing import Any, ClassVar


class UnknownValue(Enum):
    """A field was not supplied; this is distinct from ``None`` and ``False``."""

    UNKNOWN = "unknown"


UNKNOWN = UnknownValue.UNKNOWN


class EvidenceType(str, Enum):
    GRAPH = "GRAPH"
    PRD = "PRD"
    SOURCE = "SOURCE"
    DATA_FLOW = "DATA_FLOW"
    CALL_CHAIN = "CALL_CHAIN"
    COUNTER = "COUNTER"
    RUNTIME = "RUNTIME"
    CONTROL = "CONTROL"


class EvidenceLevel(str, Enum):
    E0 = "E0"
    E1 = "E1"
    E2 = "E2"
    E3 = "E3"


class VerificationStatus(str, Enum):
    UNVERIFIED = "UNVERIFIED"
    STATIC_CHECKED = "STATIC_CHECKED"
    RUNTIME_FAILED = "RUNTIME_FAILED"
    VERIFIED = "VERIFIED"
    REJECTED = "REJECTED"
    BLOCKED = "BLOCKED"
    UNSTABLE = "UNSTABLE"


class Classification(str, Enum):
    BUG = "BUG"
    IMPACT = "IMPACT"
    LEAD = "LEAD"
    CONTROL = "CONTROL"


class ReportGroup(str, Enum):
    SAME_CLASS = "同类缺陷候选"
    CALL_CHAIN_REGRESSION = "调用链回归"
    WEAK_LEAD = "弱关联线索"


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _plain(value):
    if isinstance(value, _Record):
        return value.to_dict()
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    return value


@dataclass(frozen=True, slots=True)
class _Record:

    def to_dict(self):
        # Omit missing fields; no JSON value or reserved business key means UNKNOWN.
        return {f.name: _plain(v) for f in fields(self) if (v := getattr(self, f.name)) is not UNKNOWN}

    @classmethod
    def from_dict(cls, value):
        return cls(**value)

    def to_json(self, **options):
        options.setdefault('ensure_ascii', False)
        return json.dumps(self.to_dict(), **options)

    @classmethod
    def from_json(cls, value):
        return cls.from_dict(json.loads(value))


@dataclass(frozen=True, slots=True)
class Evidence(_Record):
    """One traceable piece of evidence; a graph hit is never runtime proof."""

    evidence_type: EvidenceType
    source: Any = UNKNOWN
    associated_node: Any = UNKNOWN
    file_path: Any = UNKNOWN
    start_line: Any = UNKNOWN
    end_line: Any = UNKNOWN
    content: Any = UNKNOWN
    graph_path: Any = UNKNOWN
    snapshot: Any = UNKNOWN
    pending_review: bool = False
    inferred: bool = False
    description: Any = UNKNOWN
    checked: bool = False
    simulated: Any = UNKNOWN

    def __post_init__(self):
        object.__setattr__(self, 'evidence_type', EvidenceType(self.evidence_type))
        for flag in (self.pending_review, self.inferred, self.checked):
            if type(flag) is not bool:
                raise ValueError('Evidence flags must be boolean')
        if self.simulated is not UNKNOWN and type(self.simulated) is not bool:
            raise ValueError('simulated must be boolean when supplied')

    @property
    def usable(self):
        return not self.inferred and not self.pending_review and self.simulated in (UNKNOWN, False)

    @property
    def confirmed(self):
        return (self.usable and self.checked and _text(self.source) and _text(self.content)
                and (self.evidence_type != EvidenceType.RUNTIME or self.simulated is False))


@dataclass(frozen=True, slots=True)
class VerificationRecord(_Record):
    """A single static or runtime verification attempt."""

    round: Any = UNKNOWN
    verification_type: Any = UNKNOWN
    test_input: Any = UNKNOWN
    expected_result: Any = UNKNOWN
    actual_result: Any = UNKNOWN
    control: Any = UNKNOWN
    conclusion: VerificationStatus = VerificationStatus.UNVERIFIED
    counter_evidence: tuple[Evidence, ...] = ()
    blocked_reason: Any = UNKNOWN
    evidence: tuple[Evidence, ...] = ()
    static_analysis: Any = UNKNOWN
    observation: Any = UNKNOWN

    def __post_init__(self):
        object.__setattr__(self, 'counter_evidence', _records(Evidence, self.counter_evidence))
        object.__setattr__(self, 'evidence', _records(Evidence, self.evidence))
        object.__setattr__(self, 'conclusion', VerificationStatus(self.conclusion))
        if self.conclusion == VerificationStatus.BLOCKED and not _text(self.blocked_reason):
            raise ValueError('BLOCKED requires a reason')
        if self.conclusion in (VerificationStatus.RUNTIME_FAILED, VerificationStatus.VERIFIED):
            if not any(e.confirmed and e.evidence_type == EvidenceType.RUNTIME for e in self.evidence):
                raise ValueError('Missing checked, non-simulated runtime evidence')
            if any(v is UNKNOWN for v in (self.test_input, self.expected_result, self.actual_result)):
                raise ValueError('Missing runtime input or result')
            # JSON comparison keeps false distinct from 0, including in nested results.
            if json.dumps(self.expected_result, sort_keys=True) == json.dumps(self.actual_result, sort_keys=True):
                raise ValueError('No observed violation')


def _records(cls, items):
    return tuple(item if isinstance(item, cls) else cls.from_dict(item) for item in items)


@dataclass(frozen=True, slots=True, kw_only=True)
class Candidate(_Record, Mapping[str, Any]):
    """Unified candidate model with a legacy mapping-compatible surface."""

    candidate_id: str = field(init=False)
    cross_id: Any = UNKNOWN
    parent_ids: Any = UNKNOWN
    seed_id: Any = UNKNOWN
    parent_id: Any = UNKNOWN
    round: Any = UNKNOWN
    repository: Any = UNKNOWN
    code_node_id: Any = UNKNOWN
    method_name: Any = UNKNOWN
    file_path: Any = UNKNOWN
    start_line: Any = UNKNOWN
    end_line: Any = UNKNOWN
    declaration: Any = UNKNOWN

    feature: Any = UNKNOWN
    business_rules: list[Any] = field(default_factory=list)
    trigger_condition: Any = UNKNOWN
    expected_behavior: Any = UNKNOWN
    actual_behavior: Any = UNKNOWN
    error_mechanism: Any = UNKNOWN

    recall_channels: list[str] = field(default_factory=list)
    graph_paths: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    score: Any = UNKNOWN
    score_components: Any = UNKNOWN
    business_context: list[dict[str, Any]] = field(default_factory=list)

    evidence: tuple[Evidence, ...] = ()
    verification_status: VerificationStatus = VerificationStatus.UNVERIFIED
    verification_history: tuple[VerificationRecord, ...] = ()
    classification: Classification = Classification.LEAD

    root_cause: Any = UNKNOWN
    fix_point: Any = UNKNOWN
    independent_fix: Any = UNKNOWN
    independent_fix_reason: Any = UNKNOWN
    evidence_level: EvidenceLevel = field(init=False)

    # Existing report/ranking metadata is retained as first-class compatibility data.
    candidate_type: Any = UNKNOWN
    channel_count: int = field(init=False)
    matched_terms: list[str] = field(default_factory=list)
    write_comparison: Any = UNKNOWN
    fusion: Any = UNKNOWN
    discovery: Any = UNKNOWN
    report_group: Any = UNKNOWN
    call_chain_regression: Any = UNKNOWN

    _ALIASES: ClassVar[dict[str, str]] = {
        "path": "file_path",
        "line": "declaration",
        "channels": "recall_channels",
    }

    def __post_init__(self):
        keys = ('seed_id', 'repository', 'code_node_id', 'trigger_condition', 'error_mechanism')
        identity = {k: getattr(self, k) for k in keys if getattr(self, k) is not UNKNOWN}
        digest = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
        object.__setattr__(self, 'candidate_id', digest)
        channels = list(dict.fromkeys([*self.recall_channels, *self.graph_paths]))
        object.__setattr__(self, 'recall_channels', channels)
        object.__setattr__(self, 'channel_count', len(channels))
        object.__setattr__(self, 'verification_status', VerificationStatus(self.verification_status))
        object.__setattr__(self, 'classification', Classification(self.classification))
        if self.report_group is not UNKNOWN:
            object.__setattr__(self, 'report_group', ReportGroup(self.report_group))
        object.__setattr__(self, 'evidence', _records(Evidence, self.evidence))
        object.__setattr__(self, 'verification_history', _records(VerificationRecord, self.verification_history))
        object.__setattr__(self, 'evidence_level', self._level())
        self._validate()

    @property
    def static_record(self):
        return next((r for r in reversed(self.verification_history)
                     if isinstance(r.static_analysis, dict)), None)

    def _matches_target(self, item):
        if not item.confirmed or not _text(item.snapshot):
            return False
        if item.evidence_type == EvidenceType.PRD:
            return type(item.associated_node) is int
        return (type(self.code_node_id) is int and type(item.associated_node) is int
                and item.associated_node == self.code_node_id)

    def _level(self):
        latest = self.verification_history[-1] if self.verification_history else None
        evidence = list(self.evidence)
        for record in self.verification_history:
            evidence.extend(record.evidence)
        checked = {}
        for item in evidence:
            if self._matches_target(item):
                checked.setdefault(item.snapshot, set()).add(item.evidence_type)
        dual = {s for s, kinds in checked.items() if {EvidenceType.SOURCE, EvidenceType.PRD} <= kinds}
        if dual and latest and latest.conclusion == VerificationStatus.VERIFIED:
            for snapshot in dual:
                runtime = any(e.evidence_type == EvidenceType.RUNTIME and e.snapshot == snapshot
                              and self._matches_target(e) for e in latest.evidence)
                if runtime and any(e.evidence_type == EvidenceType.COUNTER and e.snapshot == snapshot
                                   and self._matches_target(e) for e in latest.counter_evidence):
                    return EvidenceLevel.E3
        if dual:
            return EvidenceLevel.E2
        if any(e.usable and e.evidence_type in (EvidenceType.GRAPH, EvidenceType.PRD,
                                                EvidenceType.DATA_FLOW, EvidenceType.CALL_CHAIN)
               for e in evidence):
            return EvidenceLevel.E1
        return EvidenceLevel.E0

    def _validate(self):
        status, kind = self.verification_status, self.classification
        last = self.verification_history[-1].conclusion if self.verification_history else VerificationStatus.UNVERIFIED
        if status != last:
            raise ValueError('Verification status must match latest record')
        if status == VerificationStatus.RUNTIME_FAILED and not any(
                e.evidence_type == EvidenceType.RUNTIME and self._matches_target(e)
                for e in self.verification_history[-1].evidence):
            raise ValueError('Missing runtime evidence for this method and snapshot')
        if status == VerificationStatus.VERIFIED and self.evidence_level != EvidenceLevel.E3:
            raise ValueError('VERIFIED requires checked dual sources, runtime and counter evidence')
        if (kind == Classification.CONTROL) != (status == VerificationStatus.REJECTED):
            raise ValueError('CONTROL requires REJECTED and vice versa')
        if kind in (Classification.BUG, Classification.IMPACT):
            if status != VerificationStatus.VERIFIED or not _text(self.root_cause):
                raise ValueError('A confirmed finding requires verification and a root cause')
            if kind == Classification.BUG and (self.independent_fix is not True or not _text(self.fix_point)
                                               or not _text(self.independent_fix_reason)):
                raise ValueError('BUG requires an independent fix point and rationale')
            if kind == Classification.IMPACT and self.independent_fix is not False:
                raise ValueError('IMPACT requires a shared fix')

    def with_verification(self, record: VerificationRecord, **changes):
        kind = Classification.CONTROL if record.conclusion == VerificationStatus.REJECTED else Classification.LEAD
        changes.setdefault('classification', kind)
        return replace(self, verification_history=(*self.verification_history, record),
                       verification_status=record.conclusion, **changes)

    def merge_recall(self, other):
        if self.candidate_id != other.candidate_id:
            raise ValueError('Cannot merge different candidates')
        paths = {k: list(v) for k, v in self.graph_paths.items()}
        for channel, routes in other.graph_paths.items():
            bucket = paths.setdefault(channel, [])
            bucket.extend(p for p in routes if p not in bucket)
        return replace(self, graph_paths=paths, recall_channels=self.recall_channels + other.recall_channels,
                       evidence=self.evidence + tuple(e for e in other.evidence if e not in self.evidence))

    def __getitem__(self, key):
        name = self._ALIASES.get(key, key)
        if name not in self.__slots__ or (value := getattr(self, name)) is UNKNOWN:
            raise KeyError(key)
        return value

    def __iter__(self):
        return (f.name for f in fields(self) if getattr(self, f.name) is not UNKNOWN)

    def __len__(self):
        return sum(1 for _ in self)

    @classmethod
    def from_dict(cls, value):
        raw = dict(value)
        # Legacy text merges could append graph paths without updating the original count.
        if 'channels' in raw:
            raw.pop('channel_count', None)
        for alias, name in cls._ALIASES.items():
            if alias in raw:
                raw.setdefault(name, raw.pop(alias))
        derived = {f.name: raw.pop(f.name) for f in fields(cls) if not f.init and f.name in raw}
        result = cls(**raw)
        for key, supplied in derived.items():
            if getattr(result, key) != supplied:
                raise ValueError(f'Inconsistent {key}')
        return result

    def to_legacy(self):
        result = self.to_dict()
        for alias, name in self._ALIASES.items():
            if name in result:
                result[alias] = result.pop(name)
        return result
