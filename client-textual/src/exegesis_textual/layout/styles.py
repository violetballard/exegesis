from __future__ import annotations


# Command bar, body and footer chrome.
CHROME_CSS = """
    #shell-status {
        padding: 0 1;
        height: auto;
        min-height: 2;
        content-align: center middle;
    }

    #shell-command-bar {
        width: 1fr;
        height: auto;
        align-vertical: middle;
        content-align: center middle;
    }

    #shell-command-bar-top,
    #shell-command-bar-bottom,
    #shell-command-bar-file,
    #shell-command-bar-summary,
    #shell-command-bar-terminal,
    #shell-command-bar-notebook {
        width: 1fr;
        height: auto;
        min-height: 1;
        padding: 0;
    }

    .command-link {
        height: 1;
        min-height: 1;
        margin-right: 1;
        padding: 0 1;
        background: transparent;
        color: $foreground;
        border: none;
        text-style: bold;
        content-align: center middle;
    }

    .command-link:hover {
        background: $secondary;
        color: $foreground;
    }

    .command-link:last-child {
        margin-right: 0;
    }

    #shell-body {
        height: 1fr;
    }

    #shell-footer-bar {
        height: auto;
        min-height: 1;
        padding: 0 1;
    }

    #shell-footer-confidentiality {
        width: auto;
        min-width: 14;
        height: auto;
        min-height: 1;
        margin-right: 1;
        padding: 0 1;
        content-align: center middle;
        text-style: bold;
        border: none;
    }

    #shell-footer-confidentiality.non-confidential {
        background: $error;
        color: $text;
    }

    #shell-footer-confidentiality.confidential {
        background: $success;
        color: $text;
    }

    #shell-footer-indexing {
        width: 18;
        min-width: 18;
        height: 1;
        min-height: 1;
        margin-right: 1;
        padding: 0 1;
        border: none;
        color: $text;
    }
    #shell-footer-indexing.index-current { background: $success; }
    #shell-footer-indexing.index-pending { background: #ffd75f; color: #111111; }
    #shell-footer-indexing.index-no-model { background: #ff9900; color: #111111; }
    #shell-footer-indexing.index-no-index,
    #shell-footer-indexing.index-error { background: $error; }
    #shell-footer-indexing.index-checking { background: $surface; }
    ChoiceModal.connection-test-passed .trust-dialog { border: round $success; }
    ChoiceModal.connection-test-failed .trust-dialog { border: round $error; }

    #shell-footer-hints {
        min-width: 0;
        max-width: 100%;
        overflow-x: hidden;
        width: auto;
        height: auto;
        min-height: 1;
        align-vertical: middle;
        content-align: left middle;
    }

    #shell-footer-palette,
    #shell-footer-restart {
        content-align: right middle;
    }

    #shell-footer-actions {
        width: auto;
        max-width: 100%;
        height: auto;
        align: right middle;
    }
    #shell-footer-actions Button,
    #shell-footer-hints Button {
        width: auto;
        min-width: 0;
    }

    .footer-link {
        height: auto;
        min-height: 1;
        margin-right: 1;
        padding: 0 0;
        background: transparent;
        color: $foreground;
        border: none;
        text-style: bold;
        content-align: left middle;
    }

    .footer-link:hover {
        background: $secondary;
        color: $foreground;
    }
"""

# Project, basket and document panes.
PANES_CSS = """
    #project-pane {
        width: 45;
        min-width: 45;
        border: round;
        margin-bottom: 0;
        padding: 1 1 1 1;
    }

    #project-project-actions {
        height: auto;
        margin: 0 0 1 0;
        width: 1fr;
        padding: 0;
    }

    #project-project-actions Button {
        width: 100%;
        min-width: 0;
        margin-top: 1;
        text-wrap: nowrap;
        text-overflow: ellipsis;
    }

    #project-project-actions Button:first-child {
        margin-top: 0;
    }

    #project-header {
        width: 1fr;
        height: 3;
        min-height: 3;
        margin: 1 0 1 0;
        padding: 0 1;
        content-align: center middle;
        text-style: bold;
        border-top: hkey #00ff00;
        border-bottom: hkey #00ff00;
        border-left: none;
        border-right: none;
    }

    #project-header:focus {
        background: #00ff00;
        color: $background;
        text-style: bold;
    }

    #project-browser {
        width: 1fr;
        height: 1fr;
        padding: 0 0 1 1;
        overflow-x: hidden;
        text-wrap: wrap;
    }

    #project-actions {
        height: auto;
        padding: 0 0 1 0;
    }

    .project-action-row {
        height: 1;
        min-height: 1;
        margin-top: 1;
        align-vertical: middle;
    }

    .project-action-row Button {
        width: 100%;
        text-wrap: nowrap;
        text-overflow: ellipsis;
    }

    #project-delete-action-row .trash-context-action {
        width: 1fr;
        min-width: 0;
    }

    #project-trash-restore {
        margin-right: 1;
    }

    #project-pane.tight-project-pane {
        padding: 1 0;
    }

    #project-pane.stack-trash-actions #project-delete-action-row.trash-actions {
        layout: vertical;
        height: 2;
    }

    #project-pane.stack-trash-actions .trash-context-action {
        width: 100%;
        margin-right: 0;
    }

    #document-column {
        width: 1fr;
    }

    #right-column {
        width: 45;
        min-width: 45;
    }

    #basket-pane {
        height: 15;
        min-height: 8;
        border: round;
        margin-bottom: 0;
    }

    #basket-columns {
        height: 1fr;
    }

    .basket-column {
        width: 1fr;
        margin-right: 1;
        padding: 1 1 1 1;
        border: round;
    }

    .basket-column:last-child {
        margin-right: 0;
    }

    #basket-excerpts-list,
    #basket-documents-list {
        height: 1fr;
    }

    #document-pane {
        height: 2fr;
        padding: 0;
        border: round;
        margin-top: 0;
        margin-bottom: 0;
    }

    #document-toolbar,
    #document-proposal-actions {
        height: 1;
        min-height: 1;
        padding: 0 1 0 1;
        margin-bottom: 1;
        align-vertical: middle;
    }

    #document-toolbar Button,
    #document-proposal-actions Button {
        height: auto;
        min-height: 1;
        min-width: 16;
        margin-right: 1;
        padding: 0 1;
        content-align: center middle;
    }

    #document-toolbar Button:last-child {
        margin-right: 0;
    }

    #document-toolbar .toolbar-spacer {
        width: 1fr;
    }

    #document-tabs {
        height: 1fr;
    }

    #document-tabs > ContentTabs,
    #workflow-tabs > ContentTabs {
        height: auto;
    }

    #document-tabs > ContentTabs > #tabs-scroll,
    #workflow-tabs > ContentTabs > #tabs-scroll {
        height: auto;
        overflow: auto hidden;
        scrollbar-size-horizontal: 1;
    }

    #document-tabs ContentTabs Underline {
        display: none;
        height: 0;
    }

    #document-tabs ContentTabs Tab {
        padding: 0 1;
        background: $surface-lighten-1;
        color: $text-muted;
    }

    #document-tabs ContentTabs Tab.-active {
        background: $surface-lighten-1;
        color: white;
        text-style: bold underline;
    }

    #document-tabs ContentTabs Tab.document-tab-trashed {
        color: #ff9f1a;
        text-style: strike;
    }

    #document-tabs ContentTabs Tab.document-tab-trashed.-active {
        color: #ff9f1a;
        text-style: bold underline strike;
    }

    #document-tabs ContentTabs Tab.document-tab-deleted {
        color: red;
        text-style: strike;
    }

    #document-tabs ContentTabs Tab.document-tab-deleted.-active {
        color: red;
        text-style: bold underline strike;
    }

    #document-tabs > ContentSwitcher {
        height: 1fr;
    }

    #document-tabs TabPane {
        padding: 0;
    }

    .document-editor {
        height: 1fr;
        line-pad: 1;
    }

    .document-preview-container {
        height: 1fr;
        display: none;
        padding: 0;
        overflow-y: auto;
    }

    .document-preview {
        height: auto;
        padding: 1 2;
    }
"""

# Notebook workflow pane, history cards and search results.
WORKFLOW_CSS = """
    #workflow-pane {
        height: 1.4fr;
        min-height: 12;
        padding: 0;
        border: round;
        margin-top: 0;
        margin-bottom: 0;
    }

    #workflow-header {
        height: 1;
        min-height: 1;
        padding: 0 1 0 0;
        align-vertical: middle;
    }

    #workflow-toolbar {
        height: 1;
        min-height: 1;
        padding: 0 1 0 0;
        align-vertical: middle;
    }

    #workflow-status {
        width: 1fr;
        height: 1;
        min-height: 1;
        text-wrap: nowrap;
        text-overflow: ellipsis;
        margin-left: 1;
        padding: 0 1;
        background: $surface-lighten-1;
        color: $text-muted;
    }

    #workflow-header .toolbar-spacer {
        width: 1fr;
    }

    #workflow-header Button {
        height: auto;
        min-height: 1;
        min-width: 12;
        margin-left: 1;
        padding: 0 1;
        content-align: center middle;
    }

    #workflow-toolbar Button {
        height: auto;
        min-height: 1;
        min-width: 10;
        margin-left: 1;
        padding: 0 1;
        content-align: center middle;
    }

    .compact-action-primary,
    .compact-action-warning,
    .compact-action-error,
    .compact-action-default {
        height: 1;
        min-height: 1;
        padding: 0 1;
        border: none;
        text-style: bold;
        content-align: center middle;
    }

    .compact-action-primary {
        background: $primary;
        color: $text;
    }

    .compact-action-primary:hover {
        background: $secondary;
        color: $foreground;
    }

    .compact-action-warning {
        background: $warning;
        color: $text;
    }

    .compact-action-warning:hover {
        background: $warning;
        color: $text;
    }

    .compact-action-error {
        background: $error;
        color: $text;
    }

    .compact-action-error:hover {
        background: $error;
        color: $text;
    }

    .compact-action-default {
        background: $surface;
        color: $text;
    }

    .compact-action-default:hover {
        background: $surface-lighten-1;
        color: $text;
    }

    #workflow-composer-row {
        height: 3;
        min-height: 3;
        padding: 0 1 0 0;
        align-vertical: middle;
        margin-top: 0;
        margin-bottom: 0;
    }

    #workflow-composer-input {
        width: 1fr;
        height: 3;
        min-height: 3;
        margin-right: 1;
    }

    #workflow-send {
        height: 3;
        min-height: 3;
        width: 14;
        min-width: 14;
        margin-right: 0;
        padding: 0 1;
        content-align: center middle;
    }

    #workflow-tabs {
        height: 1fr;
        margin-right: 1;
    }

    #workflow-tabs > ContentSwitcher {
        height: 1fr;
    }

    #workflow-tabs TabPane {
        height: 1fr;
        padding: 0;
    }

    .workflow-history {
        height: 1fr;
        padding: 0 0 1 0;
        overflow-y: auto;
    }

    .workflow-history > .workflow-history-block,
    .workflow-history > .workflow-history-block.workflow-history-status,
    .workflow-history > .workflow-history-block.workflow-history-status.workflow-notebook-error,
    .workflow-history > .workflow-card,
    .workflow-history > .workflow-promotion-card,
    .workflow-history > .workflow-history-placeholder {
        width: 1fr;
        margin: 0 1 1 1;
    }

    .workflow-history-block {
        height: auto;
        margin-top: 0;
        margin-bottom: 0;
        padding: 0 1 0 0;
    }

    .workflow-history-block.workflow-history-status {
        margin-top: 1;
        margin-bottom: 1;
        padding-right: 0;
    }

    .workflow-promotion-card {
        margin-top: 1;
    }

    .workflow-card,
    .workflow-history-placeholder {
        margin-top: 1;
    }

    .workflow-card:first-child,
    .workflow-history-status:first-child,
    .workflow-promotion-card:first-child,
    .workflow-history-placeholder:first-child {
        margin-top: 0;
    }

    .workflow-history-placeholder {
        color: $text-muted;
    }

    .workflow-history-label {
        height: 1;
        color: $primary;
        text-style: bold;
        margin: 0;
        padding: 0;
    }

    .workflow-history-message {
        height: auto;
        margin: 0;
        padding: 0 1 0 0;
    }

    Markdown MarkdownBlock:last-child {
        margin-bottom: 0;
    }

    Markdown MarkdownFence:last-child > Label {
        padding-bottom: 0;
    }

    .workflow-history-status-content.workflow-reasoning-card {
        border-left: thick $warning;
    }

    .workflow-history-status-content.workflow-view-suggestion-card {
        border-left: thick $primary;
    }

    .workflow-reasoning-label {
        color: $warning;
    }

    .promotion-preview {
        height: auto;
        max-height: 16;
        overflow-y: auto;
    }

    .promotion-preview-card {
        height: auto;
        border: round $primary;
        padding: 0 1;
        margin: 1 0 0 0;
    }

    .promotion-preview-card Static {
        height: auto;
    }

    .promotion-preview-title {
        text-style: bold;
    }

    .promotion-preview-actions {
        height: auto;
        margin-top: 1;
        grid-size: 2;
        grid-columns: 1fr 1fr;
        grid-rows: 1;
    }

    PrimitiveBlocks > Markdown {
        margin-bottom: 1;
    }

    PrimitiveBlocks > Markdown:last-child {
        margin-bottom: 0;
    }

    .promotion-preview-actions Button {
        width: 100%;
        height: 1;
        min-height: 1;
        min-width: 0;
        margin-right: 1;
        padding: 0 1;
    }

    .workflow-reasoning-summary {
        color: $text-muted;
        height: auto;
        min-height: 1;
        margin: 0;
        padding: 0;
    }

    .workflow-history-status-content {
        width: 100%;
        height: auto;
        min-height: 1;
        margin: 0;
        padding: 0 2 0 1;
        background: $surface-lighten-1;
        color: $text;
        border-left: thick $primary;
    }

    .workflow-history-loading-row {
        height: 1;
        min-height: 1;
        align-vertical: middle;
    }

    .workflow-notebook-error {
        width: 100%;
        height: auto;
        min-height: 1;
        padding: 0 2 0 1;
        background: $surface-lighten-1;
        color: $text;
        border-left: thick $error;
    }

    .workflow-history-block.workflow-history-status.workflow-notebook-error {
        width: 1fr;
        padding-right: 2;
    }

    .workflow-notebook-error .workflow-error-label {
        height: 1;
        margin: 0;
        color: $error;
        text-style: bold;
    }

    .workflow-notebook-error .workflow-error-body,
    .workflow-notebook-error .workflow-card-body {
        height: auto;
        margin: 0;
        padding: 0;
        color: $text;
    }

    .workflow-history-loading {
        width: 3;
        height: 1;
        min-height: 1;
        margin-right: 1;
    }

    .workflow-history-loading-text {
        width: 1fr;
        height: 1;
        min-height: 1;
        color: $text;
    }

    .workflow-card {
        height: auto;
        border: round;
        padding: 0 2 0 1;
    }

    .workflow-card-title {
        text-style: bold;
    }

    .workflow-card-meta {
        color: $text-muted;
        margin-bottom: 1;
    }

    .workflow-card-body {
        height: auto;
        margin-bottom: 1;
        padding-right: 1;
    }

    .workflow-action-result-body {
        margin-bottom: 0;
    }

    .workflow-card > Static:last-child {
        margin-bottom: 0;
    }

    .workflow-search-result {
        height: auto;
        margin-top: 1;
        padding: 0 2;
    }

    .workflow-search-result-row,
    .workflow-search-result-count,
    .workflow-search-result-add,
    .workflow-search-result-title,
    .workflow-search-result-arrow,
    .workflow-search-bulk-actions,
    .workflow-search-bulk-actions > Button {
        height: 1;
        min-height: 1;
        border: none;
    }

    .workflow-search-result-row {
        align-vertical: middle;
    }

    .workflow-search-result-add,
    .workflow-search-result-title {
        width: auto;
        min-width: 0;
        max-width: 1fr;
        padding: 0 1;
        margin-right: 1;
        background: #1f86dc;
        color: $text;
        text-style: none;
        content-align: left middle;
    }

    .workflow-search-result-add {
        width: auto;
        content-align: center middle;
        background: $warning;
    }

    .workflow-search-bulk-actions {
        margin-top: 1;
    }

    .workflow-search-bulk-actions > Button {
        width: 1fr;
        min-width: 0;
        margin-right: 1;
    }

    .workflow-search-result-title:hover {
        background: #1668b0;
        color: $text;
    }

    .workflow-search-result-add:hover {
        background: $warning-darken-1;
        color: $text;
    }

    .workflow-search-result-arrow {
        width: 3;
        min-width: 3;
        padding: 0;
        margin-right: 1;
        background: #1f86dc;
        color: $text;
        text-style: bold;
        content-align: center middle;
    }

    .workflow-search-result-arrow:hover {
        background: #1668b0;
        color: $text;
    }

    .workflow-search-result-count {
        width: auto;
        min-width: 4;
        content-align: center middle;
        margin-right: 1;
    }

    .workflow-search-result-snippet {
        height: auto;
        min-height: 1;
        max-height: 3;
        overflow: hidden;
        padding-right: 1;
        margin-top: 1;
        margin-bottom: 0;
    }

    .workflow-history-card-actions {
        height: 1;
        min-height: 1;
    }

    #action-request-input {
        margin-bottom: 1;
    }

    .workflow-history-card-actions Button {
        height: 1;
        min-height: 1;
        min-width: 12;
        margin-right: 1;
        padding: 0 1;
        content-align: center middle;
    }
"""

# Inspector pane, compact-workspace overrides and shared pane padding.
INSPECTOR_CSS = """
    #inspector-pane {
        height: 1fr;
        border: round;
        margin-bottom: 0;
    }

    #inspector-pane:focus {
        border: round $primary;
    }

    #inspector-markdown {
        height: auto;
    }

    #inspector-markdown MarkdownBlock,
    #inspector-markdown MarkdownParagraph,
    #inspector-markdown MarkdownBullet {
        color: white;
    }

    #inspector-markdown MarkdownH1,
    #inspector-markdown MarkdownH2,
    #inspector-markdown MarkdownH3 {
        color: $primary;
    }

    #inspector-excerpt-title {
        color: $primary;
        text-style: bold;
        margin-top: 1;
    }

    #inspector-excerpt-text {
        color: white;
        margin-top: 1;
    }

    #inspector-summary-actions {
        height: auto;
        margin-top: 1;
    }

    .inspector-summary-button {
        width: 1fr;
        min-width: 0;
        margin-top: 1;
        text-wrap: nowrap;
        text-overflow: ellipsis;
    }

    .inspector-summary-button:first-child {
        margin-top: 0;
    }

    #project-project-actions Button,
    .project-action-row Button,
    .inspector-summary-button {
        height: 1;
        min-height: 1;
        padding: 0;
        border: none;
        content-align: center middle;
    }

    #project-project-actions Button.-primary,
    #project-actions Button.-primary,
    .inspector-summary-button.-primary {
        border-left: outer $primary-darken-1;
        border-right: outer $primary-darken-2;
    }

    #project-project-actions Button.-warning,
    #project-actions Button.-warning,
    .inspector-summary-button.-warning {
        border-left: outer $warning-darken-1;
        border-right: outer $warning-darken-2;
    }

    #project-project-actions Button.-error,
    #project-actions Button.-error {
        border-left: outer $error-darken-1;
        border-right: outer $error-darken-2;
    }

    #inspector-document-history.wrap-history-label {
        height: 2;
        min-height: 2;
        text-wrap: wrap;
        text-overflow: fold;
    }

    .compact-workspace #inspector-pane {
        padding: 0;
        margin-right: 0;
        scrollbar-gutter: stable;
        scrollbar-size-vertical: 1;
    }

    .compact-workspace .basket-column {
        padding: 0 1;
    }

    .shell-pane {
        padding: 1 2;
        margin: 0 1 1 1;
    }
"""

# Modal dialogs.
MODALS_CSS = """
    .modal-screen-center {
        width: 1fr;
        height: 1fr;
        align: center middle;
    }

    #transcript-warning-modal,
    #project-name-modal,
    #project-delete-confirm-modal,
    #folder-delete-confirm-modal,
    #trash-delete-confirm-modal,
    #summary-progress-modal,
    #model-settings-modal {
        width: 60;
        height: auto;
        max-width: 80%;
        padding: 2 3;
        align: center middle;
        border: round;
    }

    #model-settings-modal {
        width: 104;
        max-width: 94%;
        max-height: 94%;
        overflow-y: hidden;
    }

    #transcript-warning-modal {
        width: 92;
        max-width: 94%;
        padding: 1 2;
        border: round $error;
    }
    #transcript-warning-text { color: $error; }
    #transcript-warning-dismiss { width: 24; }

    #model-settings-fields { height: 1fr; overflow-y: auto; }
    #model-settings-modal .model-settings-actions {
        layout: grid;
        grid-size: 2;
        grid-columns: 1fr 1fr;
        grid-rows: 3 3;
        grid-gutter: 1;
        height: 7;
    }
    #model-settings-modal .model-settings-actions Button { min-width: 0; width: 1fr; }

    #project-name-modal {
        width: 86;
        max-width: 94%;
    }

    #project-folder-input {
        margin-top: 1;
    }

    #model-settings-status {
        min-height: 3;
        height: auto;
        margin-bottom: 1;
        padding: 1 2;
        background: $surface-lighten-1;
    }

    #model-settings-api-key-group,
    #model-settings-standard-fields,
    #model-settings-local-fields {
        height: auto;
    }

    #model-settings-api-key-group {
        margin-top: 1;
    }

    #model-settings-standard-fields .modal-field-label,
    #model-settings-local-fields .modal-field-label {
        margin-top: 1;
    }

    #model-settings-local-context-slider {
        height: 3;
        min-height: 3;
        margin-top: 1;
        margin-bottom: 1;
        padding: 0 1;
        background: $surface-lighten-1;
    }

    .model-settings-actions Button {
        min-width: 18;
    }

    #summary-progress-modal LoadingIndicator {
        height: 1;
        margin-top: 1;
        margin-bottom: 1;
    }

    #project-update-modal {
        width: 68;
        height: 28;
        max-width: 84%;
        padding: 2 3;
        align: center middle;
        border: round;
    }

    #project-picker-modal {
        width: 72;
        height: 28;
        max-width: 88%;
        padding: 2 3;
        align: center middle;
        border: round;
    }

    #trash-document-modal {
        width: 76;
        height: auto;
        max-width: 90%;
        padding: 2 3;
        align: center middle;
        border: round;
    }

    #projects-directory-modal {
        width: 84;
        height: 30;
        max-width: 92%;
        padding: 2 3;
        align: center middle;
        border: round;
    }

    #duplicate-document-modal {
        width: 96;
        height: auto;
        max-width: 96%;
        padding: 2 2;
        align: center middle;
        border: round;
    }

    #duplicate-project-modal {
        width: 84;
        height: auto;
        max-width: 94%;
        padding: 2 3;
        align: center middle;
        border: round;
    }

    #import-browser-modal {
        width: 98;
        height: 44;
        max-height: 100%;
        max-width: 96%;
        padding: 1 2;
        align: center middle;
        border: round;
    }

    #import-browser-path {
        height: 1;
        text-wrap: nowrap;
        text-overflow: ellipsis;
        color: $text-muted;
    }

    #projects-directory-path {
        margin-bottom: 1;
        color: $text-muted;
    }

    #projects-directory-create-row {
        height: 3;
        margin-bottom: 1;
    }

    #projects-directory-new-folder-input {
        width: 1fr;
        margin-right: 1;
    }

    #projects-directory-create-folder {
        width: 20;
    }

    #projects-directory-options {
        height: 1fr;
        margin-bottom: 1;
    }

    #projects-directory-error {
        display: none;
        height: auto;
        margin-bottom: 1;
        color: $error;
    }

    #import-browser-search {
        margin-bottom: 1;
    }

    #import-browser-help {
        color: $text-muted;
        margin-bottom: 1;
    }

    #import-browser-options {
        height: 1fr;
        margin-bottom: 1;
    }

    .import-mode-help {
        color: $text-muted;
        margin-bottom: 1;
    }

    #import-progress-modal {
        width: 72;
        height: auto;
        max-width: 90%;
        padding: 2 3;
        align: center middle;
        border: round;
    }

    #import-progress-current,
    #import-progress-counts {
        margin-bottom: 1;
    }

    #import-progress-status {
        color: $text-muted;
        margin-bottom: 1;
    }

    .import-progress-actions {
        align: center middle;
    }

    #transcript-warning-text {
        margin-bottom: 1;
    }

    #project-delete-confirm-text {
        margin-bottom: 2;
    }

    #trash-document-details {
        margin-bottom: 2;
    }

    #project-modal-title {
        margin-bottom: 1;
    }

    #project-rename-active-error {
        color: $error;
        margin-bottom: 1;
    }

    #project-update-modal-subtitle {
        margin-bottom: 1;
    }

    #project-name-input,
    #project-rename-active-input,
    #project-picker-options {
        margin-bottom: 1;
    }

    #project-update-title-input,
    #project-update-folder-tree,
    #project-update-selected-folder {
        margin-bottom: 1;
    }

    #project-update-folder-tree {
        height: 1fr;
        border: tall $panel;
        padding: 0 1;
    }

    #project-update-selected-folder {
        color: $text-muted;
    }

    #project-picker-options {
        height: 1fr;
    }

    .project-modal-actions {
        height: auto;
        margin-top: 1;
        width: 100%;
        align: center middle;
    }

    .project-modal-actions Button {
        height: 3;
        min-height: 3;
        padding: 0 1;
        margin-right: 1;
        content-align: center middle;
    }

    #project-name-create {
        width: 20;
    }

    #project-name-cancel {
        width: 16;
    }

    #project-name-cancel,
    #project-rename-active-cancel,
    #project-picker-cancel,
    #projects-directory-cancel,
    #project-folder-cancel,
    #project-update-cancel,
    #project-duplicate-cancel,
    #duplicate-cancel-import,
    #import-browser-cancel,
    #project-delete-cancel,
    #trash-cancel {
        height: 3;
        min-height: 3;
        padding: 0 1;
        content-align: center middle;
    }

    /* The one shared Cancel style (colour, border and hover) for every Cancel control and the
       black controls that decline or dismiss like it (Close, Skip, Continue with keyword search). */
    #project-name-cancel,
    #project-rename-active-cancel,
    #project-picker-cancel,
    #projects-directory-cancel,
    #project-folder-cancel,
    #project-update-cancel,
    #project-duplicate-cancel,
    #duplicate-cancel-import,
    #import-browser-cancel,
    #project-delete-cancel,
    #trash-cancel,
    .duplicate-modal-actions #duplicate-cancel,
    #trust-cancel,
    SettingsPickerModal.project-security #trust-close,
    #chat-rename-cancel,
    #summary-progress-cancel,
    #model-settings-cancel,
    #import-progress-cancel,
    #trust-close,
    #trust-later,
    .duplicate-modal-cancel-actions #duplicate-cancel,
    #duplicate-skip-all-import,
    #import-progress-skip {
        background: $surface;
        color: $text;
        border-top: tall $surface-lighten-2;
        border-bottom: tall $surface-lighten-1;
    }

    #project-name-cancel:hover,
    #project-rename-active-cancel:hover,
    #project-picker-cancel:hover,
    #projects-directory-cancel:hover,
    #project-folder-cancel:hover,
    #project-update-cancel:hover,
    #project-duplicate-cancel:hover,
    #duplicate-cancel-import:hover,
    #import-browser-cancel:hover,
    #project-delete-cancel:hover,
    #trash-cancel:hover,
    .duplicate-modal-actions #duplicate-cancel:hover,
    #trust-cancel:hover,
    SettingsPickerModal.project-security #trust-close:hover,
    #chat-rename-cancel:hover,
    #summary-progress-cancel:hover,
    #model-settings-cancel:hover,
    #import-progress-cancel:hover,
    #trust-close:hover,
    #trust-later:hover,
    .duplicate-modal-cancel-actions #duplicate-cancel:hover,
    #duplicate-skip-all-import:hover,
    #import-progress-skip:hover {
        background: $surface-lighten-1;
        color: $text;
        border-top: tall $surface-lighten-3;
    }

    .import-browser-actions {
        align: center middle;
    }

    .import-browser-actions Button {
        margin-right: 1;
    }

    #import-browser-import-selected {
        width: 14;
    }

    #import-browser-cancel {
        width: 14;
    }

    #import-browser-import-files-from-folder {
        width: 16;
    }

    #import-browser-import-folder {
        width: 22;
    }

    .confirm-modal-button {
        height: 3;
        min-height: 3;
        width: 22;
        padding: 0 1;
        text-style: bold;
        content-align: center middle;
    }

    .trash-modal-actions {
        width: 100%;
        align: center middle;
    }

    .trash-modal-side-button {
        width: 12;
    }

    .trash-modal-danger-button {
        width: 26;
    }

    .trash-modal-button {
        height: 3;
        min-height: 3;
        padding: 0 1;
        text-style: bold;
        content-align: center middle;
    }

    .trash-modal-button.-primary:hover {
        background: $secondary;
        color: $foreground;
    }

    .trash-modal-button.-warning:hover {
        background: #d88818;
        color: $text;
    }

    .trash-modal-button.-error:hover {
        background: #d93636;
        color: $text;
    }

    .duplicate-modal-actions,
    .duplicate-modal-cancel-actions {
        margin-top: 1;
        align: center middle;
    }

    #duplicate-rename-input {
        margin-top: 1;
    }

    .duplicate-modal-actions Button,
    .duplicate-modal-cancel-actions Button {
        width: 18;
        margin: 0 1;
    }
    """


# Order matters: later blocks override earlier ones at equal specificity.
SHELL_CSS = CHROME_CSS + PANES_CSS + WORKFLOW_CSS + INSPECTOR_CSS + MODALS_CSS
