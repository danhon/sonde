# Sonde interface style guide

Sonde helps one operator inspect an audience and make decisions from evidence. Put the information that supports that decision next to the action. Use the terms in the [glossary](../GLOSSARY.md).

## Layout and type

- Use the existing [page shell](../sonde/web/templates/base.html), slate text and borders, and red links. Reserve color for emphasis and pair it with a text label when it carries meaning.
- Use one page heading. Place filters and actions near the data they affect. Use monospace for handles and technical identifiers, and tabular numerals for comparable counts.
- Check the page at 390 px as well as desktop width. Keep a person's identity, the available evidence, and the decision in one visible unit. On a narrow screen, a review list usually works better than columns that separate those elements.
- Keep primary controls at least 44 px high. Give interactive elements accessible names, a visible keyboard focus, and a predictable position in tab order.

## Tables

Every data column has an ascending and descending sort. Give selection and action columns accessible names. Use ↕ for an available sort, ↑ for ascending, and ↓ for descending. Place `aria-sort` on the active column header. Use the shared header control for a 44 px target and a visible keyboard focus indicator.

Sort the entire filtered result before pagination. Keep the current filters when switching sort, return to page one, and use stable tie-breakers. A table that already shows a complete report can sort in place. When a report intentionally covers a fixed window or displays a recent sample, identify that scope and sort the rows in it. Keep totals separate from detail rows.

Sort names and labels alphabetically, numbers by their raw value, and dates chronologically. Start new text sorts A–Z and new numeric and date sorts with the highest or newest values first. Keep missing values at the bottom in both directions and treat zero as a recorded value. Set a default that answers the page's main question. For a composite cell, choose the value that best matches the header. For example, Relationships sorts the **Interactions** column by the combined inbound and outbound count.

Use a native table with column headers and a caption or accessible name. Put wide tables inside a horizontal scroll container. When a narrow layout hides desktop columns, keep access to their meaningful sort options and critical data. Use a list with explicit sort controls if the task is primarily reviewing individual items.

## Status, evidence and decisions

- Say what the evidence establishes and show its source. Distinguish observed facts, inferred matches, and operator-confirmed decisions.
- Describe missing evidence and collection gaps in the view they affect. If a view has several empty states, give each a message specific to its filter or task.
- Use a primary button for the main action. Use labels that name the resulting action, such as **Accept selected** or **Refresh discovery**. Show the selected count or destination when it changes the decision.
- Present validation and concurrent-change feedback next to the form. Preserve the operator's input when they can correct it. Check the version or pending state in the write.
- Use **Circle**, **candidate**, and **member** in the interface. See the [pattern library](pattern-library.md) for working examples.
