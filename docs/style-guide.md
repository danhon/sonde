# Sonde interface style guide

Sonde helps one operator inspect an audience and make decisions from evidence. Put the information that supports that decision next to the action. Use the terms in the [glossary](../GLOSSARY.md).

## Layout and type

- Use the existing [page shell](../sonde/web/templates/base.html), slate text and borders, and red links. Reserve color for emphasis and pair it with a text label when it carries meaning.
- Use one page heading. Place filters and actions near the data they affect. Use monospace for handles and technical identifiers, and tabular numerals for comparable counts.
- Check the page at 390 px as well as desktop width. Keep a person's identity, the available evidence, and the decision in one visible unit. On a narrow screen, a review list usually works better than columns that separate those elements.
- Keep primary controls at least 44 px high. Give interactive elements accessible names, a visible keyboard focus, and a predictable position in tab order.

## Tables

Every data column has an ascending and descending sort. Selection and action columns carry controls, so give those headers accessible names and omit sort links. The header shows its active direction visually and with `aria-sort`.

Sort the entire filtered result before pagination. Keep the current filters when switching sort, return to page one, and use stable tie-breakers. Sort names and labels alphabetically, numbers by their raw value, and dates chronologically. Use the sort that answers the page's main question by default. Define where missing values go and keep that behavior consistent across directions.

Use a native table with column headers and a caption or accessible name. Put wide tables inside a horizontal scroll container. When a narrow layout hides desktop columns, keep access to their meaningful sort options and critical data. Use a list with explicit sort controls if the task is primarily reviewing individual items.

## Status, evidence and decisions

- Say what the evidence establishes and show its source. Distinguish observed facts, inferred matches, and operator-confirmed decisions.
- Describe missing evidence and collection gaps in the view they affect. If a view has several empty states, give each a message specific to its filter or task.
- Use a primary button for the main action. Use labels that name the resulting action, such as **Accept selected** or **Refresh discovery**. Show the selected count or destination when it changes the decision.
- Present validation and concurrent-change feedback next to the form. Preserve the operator's input when they can correct it. Check the version or pending state in the write.
- Use **Circle**, **candidate**, and **member** in the interface. See the [pattern library](pattern-library.md) for working examples.
