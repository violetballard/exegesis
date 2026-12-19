"""Trim read-only display tails without changing source text or stored records."""
from textual.content import Content
from textual.widgets import Label, Markdown, Static
from textual.widgets.markdown import MarkdownFence


class _TrimVisualTail:
    @property
    def visual(self):
        visual = super().visual
        if isinstance(visual, Content) and visual.plain and visual.plain[-1].isspace():
            return visual.rstrip()
        return visual


class ViewStatic(_TrimVisualTail, Static):
    pass


class ViewLabel(_TrimVisualTail, Label):
    pass


class ViewMarkdownFence(MarkdownFence):
    def compose(self):
        for child in super().compose():
            if isinstance(child, Label) and child.id == "code-content":
                yield ViewLabel(child.content, id=child.id, classes=" ".join(child.classes))
            else:
                yield child


class ViewMarkdown(Markdown):
    BLOCKS = {**Markdown.BLOCKS, "fence": ViewMarkdownFence, "code_block": ViewMarkdownFence}
