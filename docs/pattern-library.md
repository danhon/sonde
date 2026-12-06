# Sonde pattern library

Use these production templates as the source for components. Follow the [interface style guide](style-guide.md) when composing a page.

| Pattern | Use | Source |
|---|---|---|
| App shell | Navigation, page width, live activity | [base.html](../sonde/web/templates/base.html) |
| Sortable table headers | Use the `th` macro for every data column. Its query helper retains filters and resets the page. The route chooses a sort from an allowlist and sorts before limiting rows. | [_sort.html](../sonde/web/templates/_sort.html) · [Discover](../sonde/web/templates/discover.html) · [Discovery query](../sonde/db/store.py) |
| Pagination | Use the `pagination` macro with the same filter and sort state as the table. It provides Previous and Next links and a page count. | [_sort.html](../sonde/web/templates/_sort.html) · [Discover](../sonde/web/templates/discover.html) |
| Review list | Put the selection, person, and evidence together. Use `sort_links` for ordering. Keep the submit action and total selected count visible while scrolling. If the list is searchable, distinguish selections outside the results and scope bulk selection to the people shown. | [Candidate review](../sonde/web/templates/discover_detail.html) · [_sort.html](../sonde/web/templates/_sort.html) |
| Person summary | Use `who` for the handle, avatar, and verified or mutual markers. Use `bio` when a bio helps someone decide. Import the macros `with context` to retain settings. | [_sort.html](../sonde/web/templates/_sort.html) |
| Forms and batch selection | Associate external row checkboxes with the form via the HTML `form` attribute. Keep each row action in its own form so the generated HTML stays valid. | [_tags.html](../sonde/web/templates/_tags.html) · [Candidate review](../sonde/web/templates/discover_detail.html) |
| Evidence and coverage | Put explanations beside the count or decision. Use links from aggregates to the people or records behind them. | [Candidate review](../sonde/web/templates/discover_detail.html) · [Reputation](../sonde/web/templates/reputation.html) |

## Sortable table example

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

When a page contains two sortable tables, give the second one its own query keys using `order_key` and `direction_key`. See the overlap table in [Circles](../sonde/web/templates/groups.html).
