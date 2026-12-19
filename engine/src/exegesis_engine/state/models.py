from __future__ import annotations

from collections.abc import Callable, ItemsView, Iterator, Mapping, ValuesView
from copy import deepcopy
from dataclasses import dataclass, field, replace
from typing import Any, ClassVar, TypeVar

# Live ProjectItem, BasketItem and WorkflowCard values allow updates to
# their dict and list fields. Copy those containers when publishing a
# point-in-time view.


class ReadOnlyMetadata(dict[str, Any]):
    """A published metadata snapshot that preserves dictionary and list shapes."""

    _mutation_error = "published metadata is read-only"

    def __init__(self, values: Mapping[str, Any]) -> None:
        super().__init__((key, deepcopy(value)) for key, value in dict(values).items())

    def __iter__(self) -> Iterator[str]:
        # An explicit iterator also makes dict(metadata) use the public getter.
        return super().__iter__()

    def __getitem__(self, key: str) -> Any:
        return deepcopy(super().__getitem__(key))

    def get(self, key: str, default: Any = None) -> Any:
        return self[key] if key in self else default

    def items(self) -> ItemsView[str, Any]:
        return ItemsView(self)

    def values(self) -> ValuesView[Any]:
        return ValuesView(self)

    def copy(self) -> dict[str, Any]:
        return dict(self)

    def __or__(self, other: Any) -> dict[str, Any]:
        return self.copy() | other

    def __ror__(self, other: Any) -> dict[str, Any]:
        return other | self.copy()

    def __reduce_ex__(self, protocol: int) -> tuple:
        return type(self), (self.copy(),)

    def _refuse_mutation(self, *args: Any, **kwargs: Any) -> None:
        raise TypeError(self._mutation_error)

    __setitem__ = __delitem__ = __ior__ = _refuse_mutation
    clear = pop = popitem = setdefault = update = _refuse_mutation


_T = TypeVar("_T")


class _PublishedList(list[_T]):
    """Read-only membership with the same list shape as the live record."""

    _mutation_error = "published list is read-only"

    def __reduce_ex__(self, protocol: int) -> tuple:
        return type(self), (list(self),)

    def _refuse_mutation(self, *args: Any, **kwargs: Any) -> None:
        raise TypeError(self._mutation_error)

    __setitem__ = __delitem__ = __iadd__ = __imul__ = _refuse_mutation
    append = clear = extend = insert = pop = remove = reverse = sort = _refuse_mutation


class _PublishedWorkflowActions(_PublishedList[dict[str, Any]]):
    _mutation_error = "published workflow actions are read-only"


@dataclass(frozen=True)
class ProjectItem:
    id: str
    label: str
    item_type: str
    path: str
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class BasketItem:
    id: str
    item_type: str
    label: str
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class WorkflowCard:
    id: str
    card_type: str
    title: str
    body: str
    metadata: dict[str, Any] = field(default_factory=dict)
    actions: list[dict[str, Any]] = field(default_factory=list)

    def snapshot(self) -> WorkflowCard:
        return replace(
            self,
            metadata=ReadOnlyMetadata(self.metadata),
            actions=_PublishedWorkflowActions(ReadOnlyMetadata(action) for action in self.actions),
        )


@dataclass(frozen=True)
class WorkflowActionRecord:
    sequence: int
    action: str
    request: dict[str, Any] = field(default_factory=dict)
    result: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "request", ReadOnlyMetadata(self.request))
        object.__setattr__(self, "result", ReadOnlyMetadata(self.result))


@dataclass(frozen=True)
class DocumentSelection:
    start: int
    end: int
    selected_text: str = ""


@dataclass(frozen=True)
class DocumentSnapshot:
    """A point-in-time view of opened or retained document content."""

    current_document_id: str | None
    current_document_content: str
    dirty: bool = False
    current_selection: DocumentSelection | None = None
    last_saved_version_id: str | None = None
    dirty_author: str | None = None
    _dirty_hand_authors: tuple[str, ...] = ()

    @property
    def dirty_hand_authors(self) -> list[str]:
        return list(self._dirty_hand_authors)


@dataclass
class ProjectState:
    # Keep the publication guard out of the existing dataclass and JSON fields.
    __slots__ = ("__dict__", "__weakref__", "_published")

    current_project_id_or_path: str | None = None
    project_id: str | None = None
    project_items: list[ProjectItem] = field(default_factory=list)
    open_document_id: str | None = None
    sessions: list[ProjectItem] = field(default_factory=list)

    def __setattr__(self, name: str, value: Any) -> None:
        if getattr(self, "_published", False):
            raise AttributeError("published project state is read-only")
        super().__setattr__(name, value)

    def __delattr__(self, name: str) -> None:
        if getattr(self, "_published", False):
            raise AttributeError("published project state is read-only")
        super().__delattr__(name)

    def snapshot(self) -> ProjectState:
        """Publish the current project fields as a detached read-only view."""
        view = replace(
            self,
            project_items=_PublishedList(replace(item, metadata=ReadOnlyMetadata(item.metadata))
                                         for item in self.project_items),
            sessions=_PublishedList(replace(item, metadata=ReadOnlyMetadata(item.metadata))
                                    for item in self.sessions),
        )
        view._published = True
        return view


@dataclass
class DocumentState:
    current_document_id: str | None = None
    current_document_content: str = ""
    dirty: bool = False
    current_selection: DocumentSelection | None = None
    last_saved_version_id: str | None = None
    dirty_author: str | None = None
    dirty_hand_authors: list[str] = field(default_factory=list)

    def snapshot(self) -> DocumentSnapshot:
        return DocumentSnapshot(
            current_document_id=self.current_document_id,
            current_document_content=self.current_document_content,
            dirty=self.dirty,
            current_selection=self.current_selection,
            last_saved_version_id=self.last_saved_version_id,
            dirty_author=self.dirty_author,
            _dirty_hand_authors=tuple(self.dirty_hand_authors),
        )

    def mark_dirty(self, author: str | None = None) -> None:
        if author is not None:
            self.record_hand_author(author)
        self.dirty = True

    def mark_patch_applied(self, resolve_author: Callable[[], str]) -> None:
        """Mark a pending patch while preserving any hand-edit attribution."""
        self.dirty = True
        if not self.dirty_author:
            self.dirty_author = resolve_author()

    def record_hand_author(self, author: str) -> None:
        """Record who typed the unsaved text without changing the dirty flag.

        dirty_author is the latest typist; dirty_hand_authors lists every
        distinct typist since the last save, in first-typed order. The next
        save attributes its hand edits from both.
        """
        if not isinstance(author, str):
            raise TypeError(f"author must be a string or None, got {type(author).__name__}")
        self.dirty_author = author
        if author not in self.dirty_hand_authors:
            self.dirty_hand_authors.append(author)

    def clear_dirty(self) -> None:
        """Forget the unsaved-edit record once the text has been saved.

        dirty_hand_authors is rebound to a new list, so a copy taken before
        the save (a rollback checkpoint, the save's own attribution) keeps
        its contents.
        """
        self.dirty = False
        self.dirty_author = None
        self.dirty_hand_authors = []


@dataclass
class WorkflowState:
    cards: list[WorkflowCard] = field(default_factory=list)
    focused_card_id: str | None = None
    command_history: list[str] = field(default_factory=list)
    action_records: list[WorkflowActionRecord] = field(default_factory=list)
    compacted_action_records: list[WorkflowActionRecord] = field(default_factory=list)
    last_plan_card_id: str | None = None
    last_previewed_patch_id: str | None = None
    last_resolved_patch_id: str | None = None
    last_patch_preview: dict[str, Any] | None = None
    last_patch_resolution: dict[str, Any] | None = None
    last_action_status: str | None = None
    compacted_context_summary: str | None = None
    compacted_action_count: int = 0


class _PublishedBasketItems(_PublishedList[BasketItem]):
    _mutation_error = "published basket items are read-only"


@dataclass
class BasketState:
    items: list[BasketItem] = field(default_factory=list)
    selected_basket_item_id: str | None = None
    _published: ClassVar[bool] = False

    def snapshot(self) -> BasketState:
        """Publish a detached basket while preserving its public fields and types."""
        snapshot = BasketState(
            items=_PublishedBasketItems(
                replace(item, payload=ReadOnlyMetadata(item.payload)) for item in self.items
            ),
            selected_basket_item_id=self.selected_basket_item_id,
        )
        object.__setattr__(snapshot, "_published", True)
        return snapshot

    def __setattr__(self, name: str, value: Any) -> None:
        if self._published:
            raise TypeError("published basket state is read-only")
        super().__setattr__(name, value)

    def __delattr__(self, name: str) -> None:
        if self._published:
            raise TypeError("published basket state is read-only")
        super().__delattr__(name)


@dataclass
class InspectorState:
    current_inspected_object_type: str | None = None
    current_inspected_object_id: str | None = None
    current_payload: dict[str, Any] = field(default_factory=dict)


@dataclass
class AppState:
    project: ProjectState = field(default_factory=ProjectState)
    document: DocumentState = field(default_factory=DocumentState)
    workflow: WorkflowState = field(default_factory=WorkflowState)
    basket: BasketState = field(default_factory=BasketState)
    inspector: InspectorState = field(default_factory=InspectorState)
