# Sonde pattern library

Use these production templates as the source for components. Follow the [interface style guide](style-guide.md) when composing a page. For a working example, open **Settings → Pattern library** in Sonde.

| Pattern | Use | Source |
|---|---|---|
| App shell | Navigation, page width, live activity | [base.html](../sonde/web/templates/base.html) |
| Sortable paginated table | Use `th` and a base query with current filters, sort and page. Apply the sort before selecting a page. | [_sort.html](../sonde/web/templates/_sort.html) · [Discover](../sonde/web/templates/discover.html) · [Discovery query](../sonde/db/store.py) |
| Sortable report table | Use `local_th` when the displayed rows are the entire report or an explicitly scoped sample. Use raw values for formatted cells. With scripts disabled, the table keeps its default order and headings. | [Working sample](../sonde/web/templates/patterns.html) · [Bot report](../sonde/web/templates/bot_detail.html) · [Table sort](../sonde/web/static/table-sort.js) |
| Pagination | Use the `pagination` macro with the same filter and sort state as the table. It provides Previous and Next links and a page count. | [_sort.html](../sonde/web/templates/_sort.html) · [Discover](../sonde/web/templates/discover.html) |
| Mobile membership review | Put a person's checkbox, identity and evidence in the same row. Keep the creation button and count visible. Sort the existing rows in place so selections, search and open evidence survive. “Select shown” acts on the current results. Report how many checked people are outside the search. After saving, open the next pending candidate in queue order and link to the saved roster. | [Shared component](../sonde/web/templates/_membership_review.html) · [Working sample](../sonde/web/templates/patterns.html) · [Candidate review](../sonde/web/templates/discover_detail.html) |
| Person summary | Use `who` for the handle, avatar, and verified or mutual markers. Use `bio` when a bio helps someone decide. Import the macros `with context` to retain settings. | [_sort.html](../sonde/web/templates/_sort.html) |
| Forms and batch selection | Associate external row checkboxes with the form via the HTML `form` attribute. Keep each row action in its own form so the generated HTML stays valid. | [_tags.html](../sonde/web/templates/_tags.html) · [Candidate review](../sonde/web/templates/discover_detail.html) |
| Evidence and coverage | Put explanations beside the count or decision. Use links from aggregates to the people or records behind them. | [Candidate review](../sonde/web/templates/discover_detail.html) · [Reputation](../sonde/web/templates/reputation.html) |

## Sort a paginated table

```jinja
{% from "_sort.html" import pagination, th with context %}
{% set base = {'status': status, 'order': order, 'direction': direction} %}
<div class="overflow-x-auto">
  <table class="w-full text-sm">
    <caption class="sr-only">People in view</caption>
    <thead>
      <tr>
        {{ th(base, 'name', 'Name', first_direction='asc') }}
        {{ th(base, 'count', 'Count', 'right') }}
        <th scope="col"><span class="sr-only">Actions</span></th>
      </tr>
    </thead>
    <!-- Render the current page of rows. -->
  </table>
</div>
{{ pagination(base, page, pages, 'People pages') }}
```

Map the user-facing keys to fixed sort expressions on the server. Set `page_key=none` for a query-backed table without pagination. When a page contains two sortable tables, give the second one its own query keys using `order_key` and `direction_key`. See the overlap table in [Circles](../sonde/web/templates/groups.html).

## Sort a complete report in place

```jinja
{% from "_sort.html" import local_th, sort_value with context %}
<div class="overflow-x-auto">
  <table data-sort-table class="w-full text-sm">
    <caption class="sr-only">Recent sync runs</caption>
    <thead>
      <tr>
        {{ local_th('Started', 'date', initial='descending') }}
        {{ local_th('API calls', 'number', 'right') }}
      </tr>
    </thead>
    <tbody>
      {% for run in runs %}
      <tr>
        <td {{ sort_value(run.started_at) }}>{{ run.started_at[:16] }}</td>
        <td {{ sort_value(run.api_calls) }} class="text-right tabular-nums">{{ '{:,}'.format(run.api_calls) }}</td>
      </tr>
      {% endfor %}
    </tbody>
  </table>
</div>
```

Use one header row and one body, with one cell per column in each sortable row. Text can use the cell's own label. Supply `sort_value` for numbers, full date values, missing values, and cells that include controls or badges. Mark `initial` only when the server already emits that order. For a summary above the detail rows, put `data-sort-fixed` on that first row, as in [Audience composition](../sonde/web/templates/audience_composition.html).
