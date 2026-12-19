"""Responsive shell layouts that keep workspace controls mounted."""
from __future__ import annotations

from textual.geometry import Offset, Size
from textual.layout import WidgetPlacement
from textual.layouts.horizontal import HorizontalLayout
from textual.layouts.vertical import VerticalLayout
from textual.widgets import Button


class CommandRowLayout(HorizontalLayout):
    def arrange(self, parent, children, size, greedy=True):
        natural = super().arrange(parent, children, size, greedy)
        if not natural or size.width <= 0:
            return natural
        rows = [[]]
        for placement in natural:
            row = rows[-1]
            if row and WidgetPlacement.get_bounds([*row, placement]).width > size.width:
                rows.append(row := [])
            row.append(placement)
        result, y = [], 0
        for row in rows:
            bounds = WidgetPlacement.get_bounds(row)
            x = max(0, (size.width - bounds.width) // 2)
            result.extend(WidgetPlacement.translate(row, Offset(x - bounds.x, y - bounds.y)))
            y += bounds.height
        return result


class FooterControlsLayout(HorizontalLayout):
    def arrange(self, parent, children, size, greedy=True):
        natural = super().arrange(parent, children, size, greedy)
        result, shift, y = [], 0, 0
        for placement in natural:
            region, widget = placement.region, placement.widget
            # Omit the two extra cells that Button auto-width reserves.
            width = widget.label.cell_length + widget.styles.gutter.width if isinstance(widget, Button) else region.width
            x = region.x + shift
            if size.width > 0 and x > 0 and x + width > size.width:
                shift -= x
                x = 0
                y += region.height
            result.append(placement._replace(region=region._replace(x=x, y=region.y + y, width=width)))
            shift += width - region.width
        return result


class FooterLayout(HorizontalLayout):
    def arrange(self, parent, children, size, greedy=True):
        natural = super().arrange(parent, children, size, greedy)
        if len(natural) != 4 or size.width <= 0:
            return natural
        badges, hints, actions = natural[:2], natural[2:3], natural[3:]
        badge_bounds = WidgetPlacement.get_bounds(badges)
        hint_bounds = WidgetPlacement.get_bounds(hints)
        action_bounds = WidgetPlacement.get_bounds(actions)
        right = max(0, size.width - action_bounds.width)

        def place(row, bounds, x, y):
            return WidgetPlacement.translate(row, Offset(x - bounds.x, y - bounds.y))

        if WidgetPlacement.get_bounds(natural).width <= size.width:
            return [*badges, *hints, *place(actions, action_bounds, right, 0)]
        if badge_bounds.width + hint_bounds.width <= size.width:
            hint_x, hint_y = size.width - hint_bounds.width, 0
            action_y = max(badge_bounds.height, hint_bounds.height)
        elif hint_bounds.width <= size.width and badge_bounds.width <= right:
            # Keep the complete shortcut row and the bottom-right actions without adding a third row.
            return [*place(badges, badge_bounds, 0, hint_bounds.height),
                    *place(hints, hint_bounds, size.width - hint_bounds.width, 0),
                    *place(actions, action_bounds, right, hint_bounds.height)]
        else:
            hint_x, hint_y = 0, badge_bounds.height
            action_y = hint_y if hint_bounds.width <= right else hint_y + hint_bounds.height
        return [*place(badges, badge_bounds, 0, 0), *place(hints, hint_bounds, hint_x, hint_y),
                *place(actions, action_bounds, right, action_y)]


class WorkspaceLayout(HorizontalLayout):
    def arrange(self, parent, children, size, greedy=True):
        natural = super().arrange(parent, children, size, greedy)
        if len(natural) != 3 or size.width >= 180 or size.width <= 0:
            return natural
        # Keep the default 90-column writing area until both side panes reach their minimum.
        rail = min(max(20, (size.width - 90) // 2), size.width // 3)
        widths = (rail, size.width - 2 * rail, rail)
        result, x = [], 0
        for placement, width in zip(natural, widths):
            result.append(placement._replace(region=placement.region._replace(x=x, width=width)))
            x += width
        return result


class EditorColumnLayout(VerticalLayout):
    def arrange(self, parent, children, size, greedy=True):
        if len(children) != 3 or children[0].id != "basket-pane" or not 0 < size.height < 46:
            return super().arrange(parent, children, size, greedy)
        released = min(7, 46 - size.height)
        # Resolve the editor/notebook fractions with the rows freed by the basket.
        basket, *rest = super().arrange(parent, children, Size(size.width, size.height + released), greedy)
        basket = basket._replace(region=basket.region._replace(height=basket.region.height - released))
        return [basket, *WidgetPlacement.translate(rest, Offset(0, -released))]


COMMAND_ROW_LAYOUT = CommandRowLayout()
FOOTER_CONTROLS_LAYOUT = FooterControlsLayout()
FOOTER_LAYOUT = FooterLayout()
WORKSPACE_LAYOUT = WorkspaceLayout()
EDITOR_COLUMN_LAYOUT = EditorColumnLayout()
