"""Model provider settings modal and its local context budget slider."""

from __future__ import annotations

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.reactive import reactive
from textual.screen import ModalScreen
from textual.widget import Widget
from textual.widgets import Button, RadioButton, RadioSet, Select, Static

from exegesis_textual.widgets import SystemClipboardInput as Input
from exegesis_textual.layout.trust_modals import ChoiceModal
from exegesis_textual.services.model_settings import (
    MODEL_OPTIONS_BY_PROVIDER,
    PROVIDER_LABELS,
    PROVIDER_OPTIONS,
    REASONING_LABELS,
    CONTEXT_256K_TOKENS,
    DEFAULT_LOCAL_OPENAI_ENDPOINT,
    DEFAULT_MISTRAL_MODEL,
    DEFAULT_REASONING_END_TAG,
    DEFAULT_REASONING_START_TAG,
    LOCAL_CONTEXT_SNAPS,
    LOCAL_OPENAI_PROVIDER,
    ModelSettings,
    context_options_for_model,
    context_window_label,
    default_model_settings_for_provider,
    local_endpoint_problem,
    normalize_local_context_window,
    model_option,
    model_options_for_provider,
    provider_profile_from_settings,
    reasoning_options_for_model,
)


MODEL_SETTINGS_API_KEY_ID = "model-settings-api-key"
MODEL_SETTINGS_PROVIDER_ID = "model-settings-provider"
MODEL_SETTINGS_API_KEY_GROUP_ID = "model-settings-api-key-group"
MODEL_SETTINGS_STANDARD_FIELDS_ID = "model-settings-standard-fields"
MODEL_SETTINGS_LOCAL_FIELDS_ID = "model-settings-local-fields"
MODEL_SETTINGS_MODEL_ID = "model-settings-model"
MODEL_SETTINGS_REASONING_ID = "model-settings-reasoning"
MODEL_SETTINGS_CONTEXT_ID = "model-settings-context"
MODEL_SETTINGS_LOCAL_ENDPOINT_ID = "model-settings-local-endpoint"
MODEL_SETTINGS_LOCAL_MODEL_ID = "model-settings-local-model"
MODEL_SETTINGS_LOCAL_REASONING_ID = "model-settings-local-reasoning"
MODEL_SETTINGS_LOCAL_CONTEXT_SLIDER_ID = "model-settings-local-context-slider"
MODEL_SETTINGS_LOCAL_CONTEXT_INPUT_ID = "model-settings-local-context-input"
MODEL_SETTINGS_REASONING_START_TAG_ID = "model-settings-reasoning-start-tag"
MODEL_SETTINGS_REASONING_END_TAG_ID = "model-settings-reasoning-end-tag"
MODEL_SETTINGS_STATUS_ID = "model-settings-status"
MODEL_SETTINGS_SAVE_ID = "model-settings-save"
MODEL_SETTINGS_TEST_ID = "model-settings-test"
MODEL_SETTINGS_CLEAR_ID = "model-settings-clear"
MODEL_SETTINGS_SKIP_ID = "model-settings-skip"
MODEL_SETTINGS_CANCEL_ID = "model-settings-cancel"


ModelSettingsAction = tuple[str, ModelSettings, str]


class LocalContextBudgetSlider(Widget):
    can_focus = True
    value = reactive(0)

    class Changed(Message):
        def __init__(self, slider: "LocalContextBudgetSlider", value: int) -> None:
            super().__init__()
            self.slider = slider
            self.value = value

    def __init__(self, *, value: int, id: str) -> None:
        super().__init__(id=id)
        self._options = tuple(LOCAL_CONTEXT_SNAPS)
        self.value = normalize_local_context_window(value)

    def _closest_value(self, value: int) -> int:
        return min(self._options, key=lambda option: abs(option - value))

    def set_value(self, value: int, *, post: bool = True) -> None:
        clean = normalize_local_context_window(value)
        if self.value == clean:
            return
        self.value = clean
        self.refresh()
        if post:
            self.post_message(self.Changed(self, clean))

    def _track_width(self) -> int:
        return max(48, min(76, self.content_size.width - 16 if self.content_size.width else 64))

    def render(self) -> Text:
        width = self._track_width()
        options_count = max(1, len(self._options) - 1)
        index = float(len(self._options) - 1)
        for position, (low, high) in enumerate(zip(self._options, self._options[1:])):
            if self.value <= high:
                index = position + (self.value - low) / (high - low)
                break
        marker = round(index * (width - 1) / options_count)
        labels = self._scale_labels(width)
        bar = Text()
        for position in range(width):
            if position == marker:
                bar.append("●", style="bold cyan")
            elif position in self._tick_positions(width):
                bar.append("┬", style="bold")
            else:
                bar.append("━", style="dim")
        return Text.assemble(labels, "\n", bar, "  ", (self._context_label(self.value), "bold"))

    def _tick_positions(self, width: int) -> set[int]:
        options_count = max(1, len(self._options) - 1)
        return {round(index * (width - 1) / options_count) for index, _option in enumerate(self._options)}

    def _scale_labels(self, width: int) -> Text:
        cells = [" "] * width
        options_count = max(1, len(self._options) - 1)
        for index, option in enumerate(self._options[1:], start=1):
            label = self._context_label(option)
            center = round(index * (width - 1) / options_count)
            start = max(0, min(width - len(label), center - len(label) // 2))
            for offset, char in enumerate(label):
                cells[start + offset] = char
        return Text("".join(cells).rstrip(), style="dim")

    @staticmethod
    def _context_label(value: int) -> str:
        labels = {
            0: "Unknown",
            2_048: "2K",
            4_096: "4K",
            8_192: "8K",
            16_384: "16K",
            32_768: "32K",
            65_536: "64K",
            128_000: "128K",
            256_000: "256K",
            512_000: "512K",
            1_000_000: "1M",
        }
        return labels.get(value, context_window_label(value))

    def _set_from_pointer(self, event) -> None:
        width = self._track_width()
        x, _ = event.get_content_offset_capture(self)
        index = round(max(0, min(width - 1, x)) * (len(self._options) - 1) / max(1, width - 1))
        self.set_value(self._options[index])
        event.stop()

    def on_click(self, event: events.Click) -> None:
        self._set_from_pointer(event)

    def on_mouse_down(self, event: events.MouseDown) -> None:
        if event.button == 1:
            self.focus()
            self.capture_mouse()
            self._set_from_pointer(event)

    def on_mouse_move(self, event: events.MouseMove) -> None:
        if self.app.mouse_captured is self:
            self._set_from_pointer(event)

    def on_mouse_up(self, event: events.MouseUp) -> None:
        if self.app.mouse_captured is self:
            self._set_from_pointer(event)
            self.release_mouse()

    def on_key(self, event: events.Key) -> None:
        if event.key == "left":
            self.set_value(max((value for value in self._options if value < self.value), default=self._options[0]))
        elif event.key == "right":
            self.set_value(min((value for value in self._options if value > self.value), default=self._options[-1]))
        elif event.key == "home":
            self.set_value(self._options[0])
        elif event.key == "end":
            self.set_value(self._options[-1])
        else:
            return
        event.stop()


class ModelSettingsModal(ModalScreen[ModelSettingsAction | None]):
    class TestConnectionRequested(Message):
        def __init__(self, modal: "ModelSettingsModal", settings: ModelSettings, api_key: str) -> None:
            super().__init__()
            self.modal = modal
            self.settings = settings
            self.api_key = api_key

    def __init__(
        self,
        *,
        settings: ModelSettings,
        has_api_key: bool,
        has_api_keys: dict[str, bool] | None = None,
        secure_storage_available: bool = True,
        secure_storage_message: str = "",
        first_launch: bool = False,
        lock_to_local_openai: bool = False,
    ) -> None:
        super().__init__()
        self._settings = settings
        self._has_api_keys = dict(has_api_keys or {settings.provider: has_api_key})
        self._secure_storage_available = secure_storage_available
        self._secure_storage_message = secure_storage_message
        self._first_launch = first_launch
        self._lock_to_local_openai = lock_to_local_openai
        self._active_provider = settings.provider if settings.provider in PROVIDER_OPTIONS else PROVIDER_OPTIONS[0]
        if self._lock_to_local_openai:
            self._active_provider = LOCAL_OPENAI_PROVIDER

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-screen-center"):
            with Vertical(id="model-settings-modal"):
                yield Static("[b]Model Settings[/b]", id="project-modal-title")
                yield Static(
                    "Configure the notebook model provider. API keys are stored in the system keyring.",
                    id=MODEL_SETTINGS_STATUS_ID,
                    markup=False,
                )
                with VerticalScroll(id="model-settings-fields"):
                    yield Static("Provider", classes="modal-field-label")
                    with RadioSet(id=MODEL_SETTINGS_PROVIDER_ID):
                        for provider in PROVIDER_OPTIONS:
                            button = RadioButton(
                                PROVIDER_LABELS[provider],
                                value=provider == self._active_provider,
                                id=self._provider_radio_id(provider),
                            )
                            button.disabled = self._lock_to_local_openai and provider != LOCAL_OPENAI_PROVIDER
                            yield button
                    with Vertical(id=MODEL_SETTINGS_API_KEY_GROUP_ID, classes="model-settings-api-key-group"):
                        yield Static("API Key", classes="modal-field-label")
                        yield Input(placeholder=self._key_placeholder(), password=True, id=MODEL_SETTINGS_API_KEY_ID)
                    with Vertical(id=MODEL_SETTINGS_STANDARD_FIELDS_ID):
                        yield Static("Model", classes="modal-field-label")
                        yield Select(
                            self._model_select_options(self._active_provider),
                            value=self._fixed_model_select_value(),
                            id=MODEL_SETTINGS_MODEL_ID,
                            allow_blank=False,
                        )
                        yield Static("Reasoning effort", classes="modal-field-label")
                        yield Select(
                            self._reasoning_select_options(self._fixed_catalog_model_value()),
                            value=self._fixed_reasoning_select_value(),
                            id=MODEL_SETTINGS_REASONING_ID,
                            allow_blank=False,
                        )
                        yield Static("Context budget", classes="modal-field-label")
                        yield Select(
                            self._context_select_options(self._fixed_catalog_model_value()),
                            value=self._fixed_context_select_value(),
                            id=MODEL_SETTINGS_CONTEXT_ID,
                            allow_blank=False,
                        )
                    with Vertical(id=MODEL_SETTINGS_LOCAL_FIELDS_ID):
                        yield Static("Local endpoint address", classes="modal-field-label")
                        yield Input(value=self._local_profile().endpoint_url or DEFAULT_LOCAL_OPENAI_ENDPOINT, id=MODEL_SETTINGS_LOCAL_ENDPOINT_ID)
                        yield Static("Local model ID", classes="modal-field-label")
                        yield Input(value=self._local_profile().model, placeholder="Loaded local model id", id=MODEL_SETTINGS_LOCAL_MODEL_ID)
                        yield Static("Local reasoning level", classes="modal-field-label")
                        yield Input(value=self._local_profile().reasoning_effort, placeholder="Optional provider-specific value", id=MODEL_SETTINGS_LOCAL_REASONING_ID)
                        yield Static("Local context budget", classes="modal-field-label")
                        yield LocalContextBudgetSlider(
                            value=self._local_profile().context_window_tokens,
                            id=MODEL_SETTINGS_LOCAL_CONTEXT_SLIDER_ID,
                        )
                        yield Input(
                            value=str(self._local_profile().context_window_tokens),
                            placeholder="0-1000000 tokens; 0 means unknown",
                            id=MODEL_SETTINGS_LOCAL_CONTEXT_INPUT_ID,
                        )
                        yield Static("Reasoning parsing tags", classes="modal-field-label")
                        yield Input(value=self._local_profile().reasoning_start_tag or DEFAULT_REASONING_START_TAG, id=MODEL_SETTINGS_REASONING_START_TAG_ID)
                        yield Input(value=self._local_profile().reasoning_end_tag or DEFAULT_REASONING_END_TAG, id=MODEL_SETTINGS_REASONING_END_TAG_ID)
                with Horizontal(classes="project-modal-actions model-settings-actions"):
                    yield Button("Save", id=MODEL_SETTINGS_SAVE_ID, variant="warning")
                    yield Button("Test connection", id=MODEL_SETTINGS_TEST_ID, variant="primary")
                    yield Button("Clear key", id=MODEL_SETTINGS_CLEAR_ID, variant="error")
                    yield Button("Skip for now" if self._first_launch else "Cancel", id=MODEL_SETTINGS_SKIP_ID if self._first_launch else MODEL_SETTINGS_CANCEL_ID)

    def on_mount(self) -> None:
        if not self.is_attached or self._closing:
            return
        self._sync_model_controls(reset_model=False)
        # Opening Model Settings with a saved local endpoint Exegesis refuses says why, and what to change.
        endpoint_problem = (
            local_endpoint_problem(self._settings)
            if self._active_provider == LOCAL_OPENAI_PROVIDER and isinstance(self._settings, ModelSettings) else None
        )
        focus_id = (
            MODEL_SETTINGS_LOCAL_ENDPOINT_ID if endpoint_problem is not None
            else MODEL_SETTINGS_LOCAL_MODEL_ID if self._active_provider == LOCAL_OPENAI_PROVIDER
            else MODEL_SETTINGS_API_KEY_ID
        )
        self.query_one(f"#{focus_id}", Input).focus()
        self._sync_secure_storage_actions()
        if endpoint_problem is not None:
            # A local profile is saved without secure storage, so the endpoint is what needs attention.
            self._update_status(f"{endpoint_problem.reason} {endpoint_problem.action}")
        elif not self._secure_storage_available:
            self._update_status(self._secure_storage_message or "Secure credential storage is unavailable or locked.")

    def on_paste(self, event: events.Paste) -> None:
        focused = self.app.focused
        if isinstance(focused, Input):
            start, end = focused.selection
            focused.replace(" ".join(event.text.replace("\r\n", "\n").replace("\r", "\n").splitlines()), start, end)
            event.stop()

    def on_radio_set_changed(self, event: RadioSet.Changed) -> None:
        if event.radio_set.id == MODEL_SETTINGS_PROVIDER_ID:
            provider = self._provider_from_radio_id(event.pressed.id or "")
            if provider in PROVIDER_OPTIONS:
                if self._lock_to_local_openai and provider != LOCAL_OPENAI_PROVIDER:
                    return
                self._active_provider = provider
                self.query_one(f"#{MODEL_SETTINGS_API_KEY_ID}", Input).value = ""
                self.query_one(f"#{MODEL_SETTINGS_API_KEY_ID}", Input).placeholder = self._key_placeholder()
                self._sync_model_controls(reset_model=True)

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id == MODEL_SETTINGS_MODEL_ID:
            self._sync_reasoning_state(reset=True)
            self._sync_context_state(reset=True)

    def on_local_context_budget_slider_changed(self, event: LocalContextBudgetSlider.Changed) -> None:
        if event.slider.id == MODEL_SETTINGS_LOCAL_CONTEXT_SLIDER_ID:
            self.query_one(f"#{MODEL_SETTINGS_LOCAL_CONTEXT_INPUT_ID}", Input).value = str(event.value)
            event.stop()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == MODEL_SETTINGS_LOCAL_CONTEXT_INPUT_ID:
            self.query_one(f"#{MODEL_SETTINGS_LOCAL_CONTEXT_SLIDER_ID}", LocalContextBudgetSlider).set_value(
                normalize_local_context_window(event.value),
                post=False,
            )

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self.query_one(f"#{MODEL_SETTINGS_SAVE_ID}", Button).press()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        # Textual dismisses the top screen, so a queued event for a covered or
        # already dismissed settings screen must not complete its result.
        if self.app.screen is not self:
            return
        if event.button.id == MODEL_SETTINGS_SAVE_ID:
            if not self._secure_storage_available and self._active_provider != LOCAL_OPENAI_PROVIDER:
                self._update_status(self._secure_storage_message or "Secure credential storage is unavailable or locked.")
                return
            self.dismiss(("save", self._current_settings(dismissed=True), self._api_key_value()))
        elif event.button.id == MODEL_SETTINGS_TEST_ID:
            self._request_live_connection_test()
        elif event.button.id == MODEL_SETTINGS_CLEAR_ID:
            if not self._secure_storage_available:
                self._update_status(self._secure_storage_message or "Secure credential storage is unavailable or locked.")
                return
            self.dismiss(("clear", self._current_settings(dismissed=True), ""))
        elif event.button.id == MODEL_SETTINGS_SKIP_ID:
            self.dismiss(("skip", self._current_settings(dismissed=True), ""))
        elif event.button.id == MODEL_SETTINGS_CANCEL_ID:
            self.dismiss(None)

    @staticmethod
    def _provider_radio_id(provider: str) -> str:
        return f"model-settings-provider-{provider}"

    @staticmethod
    def _provider_from_radio_id(radio_id: str) -> str:
        prefix = "model-settings-provider-"
        return radio_id[len(prefix) :] if radio_id.startswith(prefix) else radio_id

    @staticmethod
    def _model_select_options(provider: str) -> list[tuple[str, str]]:
        if provider == LOCAL_OPENAI_PROVIDER:
            return [("Open model ID below", "__local_openai_model__")]
        return [(option.label, option.model) for option in model_options_for_provider(provider)]

    @staticmethod
    def _reasoning_select_options(model: str) -> list[tuple[str, str]]:
        return [(REASONING_LABELS.get(effort, effort.title()), effort) for effort in reasoning_options_for_model(model)]

    @staticmethod
    def _context_select_options(model: str) -> list[tuple[str, int]]:
        from exegesis_textual.services.model_pricing import PRICES

        price = PRICES.get(model)
        threshold = price.threshold if price else None
        return [
            (f"{context_window_label(tokens)} (higher rates above {context_window_label(threshold)} input)"
             if threshold is not None and tokens > threshold else context_window_label(tokens), tokens)
            for tokens in context_options_for_model(model)
        ]

    @staticmethod
    def _default_model_for_provider(provider: str) -> str:
        if provider == LOCAL_OPENAI_PROVIDER:
            return "__local_openai_model__"
        return default_model_settings_for_provider(provider).model

    def _local_profile(self):
        return provider_profile_from_settings(self._settings, LOCAL_OPENAI_PROVIDER)

    def _key_placeholder(self) -> str:
        if self._active_provider == LOCAL_OPENAI_PROVIDER:
            return "Stored securely" if self._has_api_keys.get(self._active_provider, False) else "Optional API key"
        label = PROVIDER_LABELS.get(self._active_provider, self._active_provider.title())
        return "Stored securely" if self._has_api_keys.get(self._active_provider, False) else f"{label} API key"

    def _fixed_model_select_value(self) -> str:
        if self._active_provider == LOCAL_OPENAI_PROVIDER or self._settings.provider != self._active_provider:
            return self._default_model_for_provider(self._active_provider)
        return self._settings.model

    def _fixed_catalog_model_value(self) -> str:
        return DEFAULT_MISTRAL_MODEL if self._active_provider == LOCAL_OPENAI_PROVIDER else self._selected_model_value()

    def _fixed_reasoning_select_value(self) -> str:
        if self._active_provider == LOCAL_OPENAI_PROVIDER:
            return model_option(DEFAULT_MISTRAL_MODEL).default_reasoning_effort
        return self._selected_reasoning_default(self._selected_model_value())

    def _fixed_context_select_value(self) -> int:
        if self._active_provider == LOCAL_OPENAI_PROVIDER:
            return CONTEXT_256K_TOKENS
        return self._selected_context_default(self._selected_model_value())

    def _api_key_value(self) -> str:
        return self.query_one(f"#{MODEL_SETTINGS_API_KEY_ID}", Input).value.strip()

    def _selected_model_value(self) -> str:
        if self._active_provider == LOCAL_OPENAI_PROVIDER and self.is_mounted:
            return self.query_one(f"#{MODEL_SETTINGS_LOCAL_MODEL_ID}", Input).value.strip()
        if self._active_provider == LOCAL_OPENAI_PROVIDER:
            return self._local_profile().model
        if not self.is_mounted:
            if self._settings.provider == self._active_provider:
                return self._settings.model
            return self._default_model_for_provider(self._active_provider)
        value = self.query_one(f"#{MODEL_SETTINGS_MODEL_ID}", Select).value
        return str(value or self._default_model_for_provider(self._active_provider))

    def _selected_reasoning_default(self, model: str) -> str:
        if self._active_provider == LOCAL_OPENAI_PROVIDER:
            return self._local_profile().reasoning_effort
        option = model_option(model)
        if self._settings.model == model and self._settings.reasoning_effort in reasoning_options_for_model(model):
            return self._settings.reasoning_effort
        return option.default_reasoning_effort

    def _selected_context_default(self, model: str) -> int:
        if self._active_provider == LOCAL_OPENAI_PROVIDER:
            return self._local_profile().context_window_tokens
        option = model_option(model)
        if self._settings.model == model and self._settings.context_window_tokens in option.context_windows:
            return self._settings.context_window_tokens
        return option.default_context_window

    def _selected_reasoning_effort(self) -> str:
        if self._active_provider == LOCAL_OPENAI_PROVIDER:
            return self.query_one(f"#{MODEL_SETTINGS_LOCAL_REASONING_ID}", Input).value.strip()
        model = self._selected_model_value()
        value = self.query_one(f"#{MODEL_SETTINGS_REASONING_ID}", Select).value
        effort = str(value or self._selected_reasoning_default(model))
        if effort not in reasoning_options_for_model(model):
            effort = model_option(model).default_reasoning_effort
        if not model_option(model).supports_reasoning():
            return "none"
        return effort

    def _selected_context_window(self) -> int:
        if self._active_provider == LOCAL_OPENAI_PROVIDER:
            return normalize_local_context_window(self.query_one(f"#{MODEL_SETTINGS_LOCAL_CONTEXT_INPUT_ID}", Input).value)
        model = self._selected_model_value()
        value = self.query_one(f"#{MODEL_SETTINGS_CONTEXT_ID}", Select).value
        try:
            tokens = int(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            tokens = self._selected_context_default(model)
        if tokens not in context_options_for_model(model):
            tokens = model_option(model).default_context_window
        return tokens

    def _current_settings(self, *, dismissed: bool) -> ModelSettings:
        model = self._selected_model_value()
        if self._active_provider == LOCAL_OPENAI_PROVIDER:
            profile = self._local_profile()
            return ModelSettings(
                provider=LOCAL_OPENAI_PROVIDER,
                model=model,
                reasoning_effort=self._selected_reasoning_effort(),
                context_window_tokens=self._selected_context_window(),
                settings_prompt_dismissed=dismissed,
                endpoint_url=self.query_one(f"#{MODEL_SETTINGS_LOCAL_ENDPOINT_ID}", Input).value.strip() or DEFAULT_LOCAL_OPENAI_ENDPOINT,
                reasoning_start_tag=self.query_one(f"#{MODEL_SETTINGS_REASONING_START_TAG_ID}", Input).value or DEFAULT_REASONING_START_TAG,
                reasoning_end_tag=self.query_one(f"#{MODEL_SETTINGS_REASONING_END_TAG_ID}", Input).value or DEFAULT_REASONING_END_TAG,
                profiles=dict(self._settings.profiles),
            )
        return ModelSettings(
            provider=self._active_provider,
            model=model,
            reasoning_effort=self._selected_reasoning_effort(),
            context_window_tokens=self._selected_context_window(),
            settings_prompt_dismissed=dismissed,
        )

    def _sync_model_controls(self, *, reset_model: bool) -> None:
        model_select = self.query_one(f"#{MODEL_SETTINGS_MODEL_ID}", Select)
        current_model = str(model_select.value or "")
        model_select.set_options(self._model_select_options(self._active_provider))
        valid_models = MODEL_OPTIONS_BY_PROVIDER.get(self._active_provider, ())
        if self._active_provider == LOCAL_OPENAI_PROVIDER:
            model_select.value = self._default_model_for_provider(self._active_provider)
        elif not reset_model and current_model in valid_models:
            model_select.value = current_model
        else:
            model_select.value = self._default_model_for_provider(self._active_provider)
        self._sync_reasoning_state(reset=True)
        self._sync_context_state(reset=True)
        self._sync_local_controls()
        self._sync_secure_storage_actions()
        self._resize_model_dialog()

    def on_resize(self) -> None:
        if self.is_mounted and self.is_attached and not self._closing:
            self._resize_model_dialog()

    def _resize_model_dialog(self) -> None:
        desired = 56 if self._active_provider == LOCAL_OPENAI_PROVIDER else 44
        self.query_one("#model-settings-modal").styles.height = max(12, min(desired, self.app.size.height - 2))

    def _sync_reasoning_state(self, *, reset: bool = False) -> None:
        if self._active_provider == LOCAL_OPENAI_PROVIDER:
            self.query_one(f"#{MODEL_SETTINGS_REASONING_ID}", Select).display = False
            return
        model = self._selected_model_value()
        reasoning = self.query_one(f"#{MODEL_SETTINGS_REASONING_ID}", Select)
        reasoning.display = True
        reasoning.set_options(self._reasoning_select_options(model))
        if reset or reasoning.value not in reasoning_options_for_model(model):  # type: ignore[operator]
            reasoning.value = self._selected_reasoning_default(model)
        supported = model_option(model).supports_reasoning()
        reasoning.disabled = not supported
        if not supported:
            reasoning.value = "none"

    def _sync_context_state(self, *, reset: bool = False) -> None:
        if self._active_provider == LOCAL_OPENAI_PROVIDER:
            self.query_one(f"#{MODEL_SETTINGS_CONTEXT_ID}", Select).display = False
            return
        model = self._selected_model_value()
        context = self.query_one(f"#{MODEL_SETTINGS_CONTEXT_ID}", Select)
        context.display = True
        context.set_options(self._context_select_options(model))
        options = context_options_for_model(model)
        if reset or context.value not in options:  # type: ignore[operator]
            context.value = self._selected_context_default(model)
        context.disabled = not model_option(model).supports_context_selector()

    def _sync_secure_storage_actions(self) -> None:
        self.query_one(f"#{MODEL_SETTINGS_SAVE_ID}", Button).disabled = not self._secure_storage_available and self._active_provider != LOCAL_OPENAI_PROVIDER
        self.query_one(f"#{MODEL_SETTINGS_CLEAR_ID}", Button).disabled = not self._secure_storage_available

    def _sync_local_controls(self) -> None:
        local = self._active_provider == LOCAL_OPENAI_PROVIDER
        self.query_one(f"#{MODEL_SETTINGS_STANDARD_FIELDS_ID}").display = not local
        self.query_one(f"#{MODEL_SETTINGS_LOCAL_FIELDS_ID}").display = local
        self.query_one(f"#{MODEL_SETTINGS_MODEL_ID}", Select).display = not local
        local_ids = (
            MODEL_SETTINGS_LOCAL_ENDPOINT_ID,
            MODEL_SETTINGS_LOCAL_MODEL_ID,
            MODEL_SETTINGS_LOCAL_REASONING_ID,
            MODEL_SETTINGS_LOCAL_CONTEXT_SLIDER_ID,
            MODEL_SETTINGS_LOCAL_CONTEXT_INPUT_ID,
            MODEL_SETTINGS_REASONING_START_TAG_ID,
            MODEL_SETTINGS_REASONING_END_TAG_ID,
        )
        for widget_id in local_ids:
            self.query_one(f"#{widget_id}").display = local

    def _update_status(self, message: str) -> None:
        self.query_one(f"#{MODEL_SETTINGS_STATUS_ID}", Static).update(f"Status: {message}")

    def _request_live_connection_test(self) -> None:
        if not self._secure_storage_available and self._active_provider != LOCAL_OPENAI_PROVIDER:
            self.complete_connection_test(self._secure_storage_message or "Secure credential storage is unavailable or locked.", passed=False)
            return
        if self._active_provider != LOCAL_OPENAI_PROVIDER and not self._has_api_keys.get(self._active_provider, False) and not self._api_key_value():
            self.complete_connection_test("An API key is missing. Paste a key or skip setup for now.", passed=False)
            return
        settings = self._current_settings(dismissed=True)
        self.query_one(f"#{MODEL_SETTINGS_TEST_ID}", Button).disabled = True
        self._update_status(f"Testing live {settings.provider_label()} connection with {settings.model_label()}...")
        self.post_message(self.TestConnectionRequested(self, settings, self._api_key_value()))

    def complete_connection_test(self, message: str, *, passed: bool) -> None:
        if not self.is_mounted or self.app.screen is not self:
            return
        self.query_one(f"#{MODEL_SETTINGS_TEST_ID}", Button).disabled = False
        self._update_status(message)
        result = ChoiceModal("Connection Test Passed" if passed else "Connection Test Failed", message, (("ok", "OK"),))
        result.add_class("connection-test-passed" if passed else "connection-test-failed")
        self.app.push_screen(result, callback=lambda _: self.query_one(f"#{MODEL_SETTINGS_TEST_ID}", Button).focus() if self.is_mounted else None)
