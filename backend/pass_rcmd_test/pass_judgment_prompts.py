"""Compact prompts for pass judgment and daily evidence review."""

from textwrap import dedent

SHARED_RULES = dedent(
    """
    Use only the supplied itinerary, traveler and calendar data, pass summary, and any
    railway or scope metadata. Search hits, editorial notes, and example stations on a
    map alone do not establish coverage. Write every reason in concise Korean,
    including issue reasons. Keep document evidence in its original language.

    Coverage
    - Identify each segment from boarded_line, actual endpoints, and its operator.
      CSV data may corroborate identity or aliases. Shared station lines are only
      candidates. A train's destination is not the rider's endpoint. For through
      services, check the operator and rules of the segment actually ridden.
    - Apply scope_type and completeness only to their stated rule, unit, and limits.
      An exhaustive list can exclude an identified ride outside that same scope
      when no other rule or exception covers it. Absence from a partial, example,
      or unknown list, or from search results, is not evidence of exclusion.
      Default missing completeness to unknown. Directly documented full-network,
      bounded-section, and explicit exclusion rules still apply.
    - Check region boundaries, through-service exceptions, train and seat limits.
      Operator coverage does not imply every section or fare is covered. Specific
      rules take priority within their scope. Keep an unresolved conflict between
      metadata and the official summary visible. Keep rider and date conditions
      separate from segment coverage.

    Status
    Use applies when supported, does_not_apply for an explicit exclusion, unmet
    mandatory requirement or verified exclusion from an exhaustive scope,
    conditional for a known condition that can change the result, and
    insufficient_info only for a material evidence gap. Identify the missing fact.

    Traveler and date
    - Treat foreign_visitor_assumed as satisfying foreign-visitor and nationality
      checks. Record passport presentation and validity as practical conditions.
      Use age for fare classification; missing pricing-only age is not an
      eligibility failure. Do not infer missing traveler facts.
    - Use date, weekday, is_weekend and stated date ranges, exceptions, and day
      boundaries. If an unknown Japanese holiday could change the result, record it
      as a condition. Record activation and consecutive validity as use conditions.
      An unselected start date alone does not make weekday or season unknowable.
      Ignore document update dates and historical product versions.
    - Leg times span all transfers, not individual trains. Use segment order.
    """
).strip()

JUDGE_PROMPT = "\n\n".join(
    (
        "Judge one pass for all supplied travel days.",
        SHARED_RULES,
        dedent(
            """
            Output
            - Return each supplied day_index and segment_id exactly once. Give each finding
              a concise reason, applicable conditions, and only material missing_information.
              Link rule claims to supplied chunk_ids.
            - Use at most one fare_findings entry per relevant kind: base_fare, seat_train,
              extra_charge. Distinguish base fare from train, reservation and seat charges.
              Describe the covered portion of partial segments. Do not calculate or infer
              fares. Avoid repeated fare details for excluded segments.
            - If revision feedback is supplied, return the full corrected judgment.
            """
        ).strip(),
    )
)

CHECKER_PROMPT = "\n\n".join(
    (
        dedent(
            """
            Independently verify one pass-day against the full supplied document and actual
            route. Treat the Judge's reasons and supporting claims as items to verify.
            """
        ).strip(),
        SHARED_RULES,
        dedent(
            """
            Verify and report material errors
            - Look for evidence that reverses a result: missed coverage or exceptions,
              unsupported inclusion or exclusion, an incorrect operator or scope, or a
              material date, eligibility, seat or fare error. Flag unnecessary conditional
              or insufficient_info if an available rule determines the result.
            - Check that reasons match statuses and coverage_counts match segments. The
              day applies when date and eligibility are satisfied and at least one segment
              is covered. A failed date or eligibility, or all segments excluded, means
              does_not_apply. An unresolved segment does not negate a confirmed use under
              satisfied date and eligibility. Do not infer coverage for the whole day.
            - Return the input day_index and date. Use entailment for supported conclusions,
              including justified uncertainty, contradiction for a material conflict or a
              clearly avoidable deferral, and neutral if the evidence cannot settle the
              finding. Prefer a material contradiction over neutral when both exist.
            - Fill issues only for material errors affecting the day, a segment, or later
              fare calculations. Use the existing trip, day:N or segment scope_id.
              Acknowledge uncertainty already recorded instead of reporting it as missing.
            - For entailment or contradiction, select supporting or opposing evidence_ids
              from evidence_lines. Do not generate quotations or IDs. A day without
              segments needs no document citation. Do not recommend or compare prices.
            """
        ).strip(),
    )
)
