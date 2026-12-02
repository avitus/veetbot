from types import SimpleNamespace

from candidate import diversify


def row(number, text):
    return SimpleNamespace(
        belief_id=number,
        statement=text,
        subject=f"lot {number}",
        conflict_with=[],
        blocked=False,
        review_reason=None,
    )


def test_crowded_window_keeps_six_results_and_the_best_semantic_match():
    rows = [row(n, f"Lot {n} lists the same replacement part for model N.") for n in range(7)]
    rows.append(row(7, "My bench unit takes the square replacement."))
    rows.append(row(8, "Lot 8 lists the same replacement part for model N."))
    selected = diversify(rows, budget=7, dense_ids=[7])
    assert [item.belief_id for item in selected] == [0, 1, 2, 3, 4, 5, 7, 6, 8]


def test_distinct_results_or_a_visible_semantic_match_keep_their_order():
    rows = [row(n, str(n)) for n in range(8)]
    assert diversify(rows, budget=7, dense_ids=[7]) == rows
    assert diversify(rows, budget=7, dense_ids=[3]) == rows


def test_never_promote_a_blocked_or_conflicting_record():
    rows = [row(n, f"Lot {n} lists the exact same spare part.") for n in range(8)]
    rows.append(row(8, "An independent compatibility fact."))
    rows[-1].blocked = True
    assert diversify(rows, budget=7, dense_ids=[8]) == rows
    rows[-1].blocked = False
    rows[6].conflict_with = [4]
    assert diversify(rows, budget=7, dense_ids=[8]) == rows


def test_keep_a_distinct_quote_even_when_nearly_all_its_words_repeat():
    rows = [
        row(n, f"Lot {n} confirmed stock for the replacement part and ships on day {n + 20}.")
        for n in range(7)
    ]
    rows.append(row(7, "An unconfirmed inquiry mentions the same parts and shipping schedule."))
    assert diversify(rows, budget=7, dense_ids=[7]) == rows


def test_never_lift_an_attention_flagged_candidate_over_direct_evidence():
    rows = [row(n, f"Lot {n} lists the exact same spare part.") for n in range(8)]
    rows.append(row(8, "An independent compatibility fact."))
    rows[-1].review_reason = "source_learned"
    assert diversify(rows, budget=7, dense_ids=[8]) == rows


def test_dense_neighbors_that_repeat_the_window_do_not_hide_the_first_new_fact():
    rows = [row(n, f"Lot {n} lists the same replacement part for model N.") for n in range(10)]
    rows.append(row(10, "My bench unit takes the square replacement."))
    selected = diversify(rows, budget=7, dense_ids=[1, 8, 2, 9, 10])
    assert [item.belief_id for item in selected[:7]] == [0, 1, 2, 3, 4, 5, 10]


def test_seven_suppliers_that_all_fit_keep_their_slots():
    rows = [row(n, f"Lot {n} lists the same replacement part for model N.") for n in range(7)]
    rows.append(row(7, "A blank tender for this supply list."))
    assert diversify(rows, budget=7, dense_ids=[7]) == rows


def test_a_value_repeated_from_the_label_remains_part_of_the_offer():
    rows = [
        row(n, f"Lot {n} quotes {n} days for the common spare part on standard shipping.")
        for n in range(10)
    ]
    rows.append(row(10, "Blank request."))
    assert diversify(rows, budget=7, dense_ids=[10]) == rows


def test_distinct_delivery_values_that_match_subject_numbers_keep_their_places():
    rows = [row(n, f"Dispatch takes {n} days for the same replacement part.") for n in range(1, 9)]
    rows.append(row(9, "An independent compatibility fact."))
    assert diversify(rows, budget=7, dense_ids=[9]) == rows
