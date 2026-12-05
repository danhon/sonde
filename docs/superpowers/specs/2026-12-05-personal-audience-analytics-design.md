# Personal audience analytics

The operator confirmed the design direction for important followers and reputation. This document also records the agreed decisions for audience composition. [Glossary](../../../GLOSSARY.md)

## Who important follows me?

Look across all current followers by default. Someone can be worth finding even if they followed before Sonde started collecting data. Show recent important arrivals separately so the operator can see who started paying attention lately.

Use public standing for the default view. A large audience, recognized work, or a meaningful institutional role can each be enough to surface a follower. Show the evidence for each person. Provide a separate view for people who matter in the operator's circles.

Lead with the person's name and the strongest reason they surfaced. Keep the scoring breakdown available in the details.

The initial public-standing view uses Sonde's existing large-account threshold, supported institutional evidence, and recognition from matched public records. Each result names the evidence used. Recent important arrivals use the public standing evidence available today.

## Is my reputation growing?

Start with the operator's own history. Compare the last 30 complete UTC days with the preceding 30. Keep changes in who pays attention visible alongside changes in the response to the operator's work.

An important arrival is an event worth showing on its own. A series of important arrivals and repeated attention to the operator's work provide different evidence about change over time. Make the events behind each comparison easy to inspect.

Count sustained attention when a person responds across at least two separate posts or conversations in the period. Show repeat likes, replies, and public shares separately. Count a single busy thread as one conversation.

Show observations even during periods with incomplete collection. Describe a signal as up or down only when the coverage for the two periods supports the comparison.

Lead with concrete changes the operator can open for evidence. A headline could show three important arrivals and four more repeat responders. A combined reputation score is a later product decision. Departures belong in [Changes](../../../sonde/web/templates/changes.html).

## Dashboard and digest

Use the dashboard to answer both questions. The digest surfaces noteworthy new events and links to the evidence on the dashboard.

## Assessment of current Sonde

- The current influence ranking already includes audience size, institutional evidence, and external recognition. It combines those signals with affinity. The default table shows the combined score, with its breakdown on follower detail. [Influence ranking](../../../sonde/web/templates/influential.html) · [Scoring](../../../sonde/scoring.py)
- The dashboard shows audience growth and top followers. Post Responses shows captured people, reactions, and coverage. The proposed period comparison would bring those observations into one report. [Dashboard](../../../sonde/web/templates/index.html) · [Post Responses](../../../sonde/web/templates/post_responses.html)

## Proposed review with the operator's data

- Review the first screen for a person the operator would expect and someone they are glad Sonde surfaced. Check that the strongest reason for each is understandable and traceable.
- Compare the two periods using actual arrivals and repeat responders. Check that the operator can open the names and interactions behind each headline.
- Review a period with incomplete collection. Check that the available observations are useful and that Sonde withholds a growth verdict where coverage is insufficient.

## What kind of people follow me?

The second question in personal audience analytics is about the makeup of the operator's audience. Sonde's existing institutions, affiliations, and circles are starting points for that view. [Institutions](../../../sonde/web/templates/institutions.html) · [Circles](../../../sonde/web/templates/groups.html)

Show three views of the audience. Describe what followers do, where they are affiliated, and which circles they belong to. Let the operator open the people behind each count.

Use supported classifications and affiliations and confirmed circle memberships in the headline counts. Show unreviewed guesses separately for the operator to assess. Report how much of the audience Sonde could classify in each view.

Count a person once in each group they belong to and once in the total number of classified people. Use the full visible audience as the denominator for headline counts. For example, show 120 journalists identified among 1,000 visible followers, with 300 people classified by occupation. A share of classified people can appear alongside that count with its own denominator.

Compare visible current followers who arrived in the last 30 days with longer-standing visible followers. Use present-day classifications for both groups and show each group's coverage. Report unknown arrival timing separately when Sonde cannot establish which group a person belongs to.

Use current affiliations in the headline institution counts. Show former roles separately on institution detail. Start the occupation view with recognizable categories such as journalists, engineers, researchers, and designers. Require evidence about what the person does to assign an occupation and show that evidence in the results.

Show a short audience composition summary on the personal dashboard. Link to the complete breakdown and the comparison with recent arrivals in a dedicated report.

Today, the Circles chart counts a selected part of the audience and includes unreviewed memberships. The Institutions page counts stored affiliations among visible current followers and shows current and former affiliations separately. These counts describe different sets of evidence. [Circles counts](../../../sonde/db/store.py#L2210) · [Institution counts](../../../sonde/db/store.py#L2986)

### Proposed review with the operator's data

- Open a headline count and check that its people match the count and the stated audience. Include someone with supported occupations in two groups and check that the classified total counts them once.
- Inspect an occupation, a current affiliation, a former role, and an unreviewed circle suggestion. Check that the evidence explains each result and that each appears in the appropriate count or review list.
- Compare recent arrivals with longer-standing followers. Check whether the report surfaces a difference the operator finds interesting and makes coverage clear enough to judge it.
