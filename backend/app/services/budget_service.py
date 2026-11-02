import uuid
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from typing import Iterable, Optional

from sqlalchemy import select, func, case
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.models.budget import Budget
from app.models.budget_group import BudgetGroup, BudgetGroupCap, BudgetGroupCategory
from app.models.category import Category
from app.models.category_group import CategoryGroup
from app.models.transaction import Transaction
from app.models.user import User
from app.schemas.budget import (
    MAX_BUDGET_AMOUNT,
    BudgetBatchCreate,
    BudgetCreate,
    BudgetGroupCreate,
    BudgetGroupUpdate,
    BudgetGroupVsActual,
    BudgetRead,
    BudgetSuggestion,
    BudgetSuggestionResponse,
    BudgetUpdate,
    BudgetVsActual,
)
from app.services.viewer_currency import viewer_currency
from app.services._query_filters import (
    is_money_back,
    counts_as_user_pnl,
    counts_as_spending,
    forecast_owner_share_fractions,
    line_category_id,
    line_primary_or_amount,
    money_back_ids,
    owner_split_offset_by_category,
    pnl_direction,
    reporting_date_col,
    user_pnl_parts,
    with_category_lines,
)
from app.services.admin_service import get_credit_card_accounting_mode
from app.services.dashboard_service import (
    _get_forecast_transactions,
    _get_recurring_projections,
)
from app.services.fx_rate_service import convert, has_rate
from app.core.config import get_settings


async def _primary_currency(session: AsyncSession, user_id: uuid.UUID) -> str:
    user = await session.get(User, user_id)
    return user.primary_currency if user else get_settings().default_currency


async def amount_in_currency(
    session: AsyncSession,
    amount: Decimal,
    currency: Optional[str],
    target_currency: str,
    month: date,
) -> Decimal:
    """A budget limit in `target_currency`, at the rate of its month.

    A limit keeps the number and currency it was typed in, so switching the
    display currency and back gives the same number. A row with no currency
    reads as the viewer's own.
    """
    if not currency or currency == target_currency:
        return amount
    converted, _ = await convert(
        session, amount, currency, target_currency, min(month, app_today())
    )
    return converted


async def budget_reads(
    session: AsyncSession,
    budgets: list[Budget],
    user_id: uuid.UUID,
    month: Optional[date] = None,
) -> list[BudgetRead]:
    """Budgets as the API returns them, with `amount_primary` in the viewer's currency.

    Converted at the rate of `month` when one was asked for, the same rate
    the comparison for that month uses, else at each budget's own month.
    """
    primary = await _primary_currency(session, user_id)
    reads = []
    for budget in budgets:
        read = BudgetRead.model_validate(budget)
        read.amount_primary = await amount_in_currency(
            session,
            budget.amount,
            budget.currency,
            primary,
            month.replace(day=1) if month else budget.month,
        )
        reads.append(read)
    return reads


def resolve_budgets(budgets: Iterable[Budget], month_start: date) -> dict[str, Budget]:
    """The budget that applies to each category (by id string) in a month.

    Resolution order:
    1. Month-specific override (is_recurring=false, month=M) takes priority
    2. Most recent recurring default (is_recurring=true, month<=M) as fallback

    Fork: a recurring default whose ``end_month`` is before M no longer
    applies, and the most recent default still running takes its place:
    a temporary budget laid over an open-ended one hands back to it after
    its end month (owner 2026-10-17). An edit from a later month ends the
    record it copies (``update_budget``), so that one does not come back.
    """
    latest: dict[str, Budget] = {}
    overrides: dict[str, Budget] = {}
    for b in budgets:
        cat_id = str(b.category_id)
        if b.is_recurring:
            running = b.month <= month_start and (b.end_month is None or month_start <= b.end_month)
            if running and (cat_id not in latest or b.month > latest[cat_id].month):
                latest[cat_id] = b
        elif b.month == month_start:
            overrides[cat_id] = b
    resolved = dict(latest)
    resolved.update(overrides)
    return resolved


async def _budgets_up_to(session: AsyncSession, workspace_id: uuid.UUID, month_start: date) -> list[Budget]:
    """Every budget that could apply in or after ``month_start``'s month."""
    result = await session.execute(
        select(Budget).where(Budget.workspace_id == workspace_id, Budget.month <= month_start)
    )
    return list(result.scalars().all())


async def _build_budget_map(
    session: AsyncSession, workspace_id: uuid.UUID, month_start: date
) -> dict[str, tuple[Decimal, bool, Optional[str]]]:
    """Build a map of category_id -> (amount, is_recurring, currency) for the
    given month (see ``resolve_budgets``)."""
    resolved = resolve_budgets(await _budgets_up_to(session, workspace_id, month_start), month_start)
    return {cat_id: (b.amount, b.is_recurring, b.currency) for cat_id, b in resolved.items()}


async def get_budgets(
    session: AsyncSession, workspace_id: uuid.UUID, month: Optional[date] = None
) -> list[Budget]:
    if not month:
        query = select(Budget).where(Budget.workspace_id == workspace_id)
        result = await session.execute(query.order_by(Budget.month.desc()))
        return list(result.scalars().all())

    month_start = month.replace(day=1)
    budgets = await _budgets_up_to(session, workspace_id, month_start)
    resolved = resolve_budgets(budgets, month_start)
    # Two authors can hold the same slot (a category's month and kind); each keeps a row.
    slots = {(str(b.category_id), b.month, b.is_recurring) for b in resolved.values()}
    rows = [b for b in budgets if (str(b.category_id), b.month, b.is_recurring) in slots]
    return sorted(rows, key=lambda b: b.month, reverse=True)


def _month_before(month_start: date) -> date:
    if month_start.month == 1:
        return month_start.replace(year=month_start.year - 1, month=12)
    return month_start.replace(month=month_start.month - 1)


def _check_end_month(month: date, is_recurring: bool, end_month: Optional[date]) -> Optional[date]:
    """Fork: an end month belongs to a recurring budget and is not before its start."""
    if end_month is None:
        return None
    end_month = end_month.replace(day=1)
    if not is_recurring:
        raise ValueError("Only a recurring budget has an end month")
    if end_month < month:
        raise ValueError("End month is before the start month")
    return end_month


async def get_budget(
    session: AsyncSession, budget_id: uuid.UUID, workspace_id: uuid.UUID
) -> Optional[Budget]:
    result = await session.execute(
        select(Budget).where(Budget.id == budget_id, Budget.workspace_id == workspace_id)
    )
    return result.scalar_one_or_none()


async def create_budget(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    data: BudgetCreate,
) -> Budget:
    """Create a budget for a category of the workspace.

    The category is checked here, as the batch does, so an id from another
    workspace or an unknown one fails with a readable error instead of the
    driver's.
    """
    known = (
        await session.execute(
            select(Category.id).where(
                Category.id == data.category_id,
                Category.workspace_id == workspace_id,
            )
        )
    ).scalar_one_or_none()
    if known is None:
        raise ValueError("Category not found")

    month = data.month.replace(day=1)
    budget = Budget(
        user_id=user_id,
        workspace_id=workspace_id,
        category_id=data.category_id,
        amount=data.amount,
        currency=await _primary_currency(session, user_id),
        month=month,
        is_recurring=data.is_recurring,
        end_month=_check_end_month(month, data.is_recurring, data.end_month),
    )
    session.add(budget)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise ValueError("A budget for this category already exists for this month")
    await session.refresh(budget)
    return budget


async def update_budget(
    session: AsyncSession,
    budget_id: uuid.UUID,
    workspace_id: uuid.UUID,
    data: BudgetUpdate,
    user_id: Optional[uuid.UUID] = None,
) -> Optional[Budget]:
    """Change a budget; a new amount is in the editor's currency (`user_id`).

    Without a rate between the budget's currency and the editor's, the editor
    was shown the stored number as it is, so the new amount stays in the
    budget's own currency.
    """
    budget = await get_budget(session, budget_id, workspace_id)
    if not budget:
        return None
    currency = budget.currency
    if data.amount is not None:
        editor_currency = await _primary_currency(session, user_id or budget.user_id)
        month = (data.effective_month or budget.month).replace(day=1)
        if not budget.currency or await has_rate(
            session, budget.currency, editor_currency, min(month, app_today()),
            allow_fetch=False,
        ):
            currency = editor_currency

    end_given = "end_month" in data.model_fields_set
    if budget.is_recurring and data.effective_month:
        effective = data.effective_month.replace(day=1)
        if effective != budget.month:
            # Create a new recurring record with new effective-from month
            new_budget = Budget(
                user_id=budget.user_id,
                workspace_id=budget.workspace_id,
                category_id=budget.category_id,
                amount=data.amount if data.amount is not None else budget.amount,
                currency=currency,
                month=effective,
                is_recurring=True,
                # Fork: the end month carries over unless one is given.
                end_month=_check_end_month(
                    effective, True, data.end_month if end_given else budget.end_month
                ),
            )
            # Fork: the copy replaces this record from its month, so this one
            # ends the month before (it would otherwise come back after the
            # copy's end month, see ``resolve_budgets``).
            if budget.month < effective and (budget.end_month is None or budget.end_month >= effective):
                budget.end_month = _month_before(effective)
            session.add(new_budget)
            await session.commit()
            await session.refresh(new_budget)
            return new_budget

    # Update in place (non-recurring, or same effective-from month)
    changes = data.model_dump(exclude_unset=True, exclude={"effective_month"})
    if "end_month" in changes:
        changes["end_month"] = _check_end_month(budget.month, budget.is_recurring, changes["end_month"])
    for key, value in changes.items():
        setattr(budget, key, value)
    budget.currency = currency

    await session.commit()
    await session.refresh(budget)
    return budget


async def delete_budget(
    session: AsyncSession, budget_id: uuid.UUID, workspace_id: uuid.UUID
) -> bool:
    budget = await get_budget(session, budget_id, workspace_id)
    if not budget:
        return False

    await session.delete(budget)
    await session.commit()
    return True


def _month_bounds(month: Optional[date]) -> tuple[date, date]:
    """First day of ``month`` (default: this month) and of the month after."""
    if not month:
        month = app_today().replace(day=1)
    month_start = month.replace(day=1)
    if month_start.month == 12:
        month_end = month_start.replace(year=month_start.year + 1, month=1)
    else:
        month_end = month_start.replace(month=month_start.month + 1)
    return month_start, month_end


async def _spending_by_category(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    primary_currency: str,
    accounting_mode: str,
    range_start: date,
    range_end: date,
) -> tuple[dict[str, Decimal], dict[str, Decimal]]:
    """Net spending per category (id string) over ``[range_start, range_end)``:
    the actual amount, and the projected one (actual plus the recurring and
    pending/future rows still to come). Fork: shared by category budgets and
    budget groups."""
    viewer = await viewer_currency(session, primary_currency)
    report_date = reporting_date_col(accounting_mode)

    # Get actual spending by category for this month (exclude transfer pairs)
    # Net spending = Debits - money back (#1177): a credit in an income
    # category is income, not a refund on it
    # Use amount_primary for multi-currency support
    spending_result = await session.execute(
        with_category_lines(
            select(
                line_category_id(),
                func.sum(
                    case(
                        (Transaction.type == "debit", line_primary_or_amount(viewer)),
                        (is_money_back(line_category_id()), -line_primary_or_amount(viewer)),
                        else_=0,
                    )
                ),
            ).select_from(Transaction)
        )
        .where(
            Transaction.workspace_id == workspace_id,
            report_date >= range_start,
            report_date < range_end,
            line_category_id().isnot(None),
            report_date <= app_today(),
            Transaction.status == "posted",
            counts_as_user_pnl(line_category_id()),
        )
        .group_by(line_category_id())
    )
    # Signed until the offsets are in: a category whose raw net is zero or
    # negative (a payback booked in it) can still end up with spending once
    # a reimbursement offset takes that credit out.
    spending_map: dict[str, Decimal] = {}
    for row in spending_result.all():
        spending_map[str(row[0])] = row[1] or Decimal("0")

    # Subtract non-owner shares of own splits — only the user's share counts.
    own_offset = await owner_split_offset_by_category(
        session, user_id, range_start, range_end,
        use_effective_date=accounting_mode == "accrual",
        primary_currency=primary_currency,
        workspace_id=workspace_id,
    )
    for cat_uuid, total in own_offset.items():
        if cat_uuid is None:
            continue
        cat_id = str(cat_uuid)
        spending_map[cat_id] = spending_map.get(cat_id, Decimal("0")) - Decimal(str(total))

    # Layer in the user's share from group splits — concert tickets
    # paid by a friend are still the user's expense in the budget
    # picture for the matching category. FX-convert per currency to
    # match the rest of the budget (everything else is in primary).
    from app.services._query_filters import (
        resolve_viewer_category_map,
        viewer_shared_spending_by_category,
    )

    shared_by_cat = await viewer_shared_spending_by_category(
        session, user_id, range_start, range_end,
        use_effective_date=accounting_mode == "accrual",
        primary_currency=primary_currency,
        exclude_workspace_id=workspace_id,
    )
    if shared_by_cat:
        shared_cat_map = await resolve_viewer_category_map(
            session, shared_by_cat.keys(), workspace_id
        )
        for cat_uuid, total in shared_by_cat.items():
            mapped_cat = shared_cat_map.get(cat_uuid) if cat_uuid is not None else None
            if mapped_cat is None:
                continue
            cat_id = str(mapped_cat.id)
            spending_map[cat_id] = spending_map.get(cat_id, Decimal("0")) + Decimal(str(total))

    projected_spending_map = dict(spending_map)
    # Every layer is in: a category with more money back than spending has none.
    spending_map = {cat_id: net for cat_id, net in spending_map.items() if net > 0}

    # Add projected recurring transactions for this month (converted to primary currency)
    projections = await _get_recurring_projections(
        session, workspace_id, range_start, range_end, accounting_mode=accounting_mode,
    )
    money_back = await money_back_ids(session, [proj["category_id"] for proj in projections])
    for proj in projections:
        if not proj["category_id"]:
            continue
        if proj["type"] != "debit" and proj["category_id"] not in money_back:
            continue
        cat_id = str(proj["category_id"])
        converted, _ = await convert(
            session, Decimal(str(proj["amount"])), proj["currency"], primary_currency,
        )
        if proj["type"] != "debit":
            converted = -converted
        projected_spending_map[cat_id] = projected_spending_map.get(cat_id, Decimal("0")) + converted

    forecast_transactions = await _get_forecast_transactions(
        session, workspace_id, range_start, range_end,
        range_date_col=report_date,
    )
    forecast_fractions = await forecast_owner_share_fractions(
        session, user_id, forecast_transactions, primary_currency=primary_currency
    )
    for tx in forecast_transactions:
        # A pending refund nets its category, as on the dashboard (#1177).
        parts = [
            (category_id, category, ratio if tx.type == "debit" else -ratio)
            for category_id, category, ratio in user_pnl_parts(tx)
            if category_id is not None and pnl_direction(tx.type, category) == "expense"
        ]
        if not parts:
            continue
        amount = await viewer.convert(
            session, tx.user_id, tx.amount_primary, tx.date,
            currency=tx.currency, amount=tx.amount,
        )
        if amount is not None:
            converted = abs(Decimal(str(amount)))
        else:
            converted, _ = await convert(
                session, Decimal(str(abs(tx.amount))), tx.currency, primary_currency,
            )
        converted *= forecast_fractions.get(tx.id, 1)
        for part_category_id, _, ratio in parts:
            cat_id = str(part_category_id)
            projected_spending_map[cat_id] = projected_spending_map.get(cat_id, Decimal("0")) + converted * ratio
    # A negative owner share can pull a category below zero; like posted
    # spending, a category that ends up nonpositive drops out.
    for cat_id, total in list(projected_spending_map.items()):
        if total <= 0:
            del projected_spending_map[cat_id]

    return spending_map, projected_spending_map


async def get_budget_vs_actual(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    month: Optional[date] = None,
) -> list[BudgetVsActual]:
    month_start, month_end = _month_bounds(month)
    prev_month_start = _month_before(month_start)
    prev_month_end = month_start

    # Get all categories for this workspace with their groups
    cats_result = await session.execute(
        select(Category, CategoryGroup)
        .outerjoin(CategoryGroup, Category.group_id == CategoryGroup.id)
        .where(Category.workspace_id == workspace_id)
    )
    all_categories = cats_result.all()

    if not all_categories:
        return []

    # Get budgets for this month (with recurring resolution)
    resolved = resolve_budgets(await _budgets_up_to(session, workspace_id, month_start), month_start)
    budget_map = {
        cat_id: (b.amount, b.is_recurring, b.currency, b.end_month) for cat_id, b in resolved.items()
    }

    # Viewer's primary currency for FX conversion + reporting mode
    primary_currency = await _primary_currency(session, user_id)
    accounting_mode = await get_credit_card_accounting_mode(session)

    spending_map, projected_spending_map = await _spending_by_category(
        session, workspace_id, user_id, primary_currency, accounting_mode, month_start, month_end,
    )
    # The previous month the same way, so the trend comparison is apples-to-apples.
    prev_spending_map, projected_prev_spending_map = await _spending_by_category(
        session, workspace_id, user_id, primary_currency, accounting_mode, prev_month_start, prev_month_end,
    )

    comparisons = []
    for category, group in all_categories:
        cat_id = str(category.id)
        actual = spending_map.get(cat_id, Decimal("0"))
        projected = projected_spending_map.get(cat_id, Decimal("0"))
        prev_actual = prev_spending_map.get(cat_id, Decimal("0"))
        projected_prev = projected_prev_spending_map.get(cat_id, Decimal("0"))
        budget_entry = budget_map.get(cat_id)
        budget_amount = None
        budget_cleared = False
        is_recurring = False
        if budget_entry:
            amount, is_recurring, currency, _end = budget_entry
            budget_cleared = amount == 0
            # Spending is in the viewer's currency, so the limit is too.
            budget_amount = await amount_in_currency(
                session, amount, currency, primary_currency, month_start
            )

        # Skip categories with no spending in either month and no budget
        if actual == 0 and projected == 0 and prev_actual == 0 and projected_prev == 0 and budget_amount is None:
            continue

        percentage = None
        if budget_amount and budget_amount > 0:
            percentage = round(float(projected / budget_amount * 100), 1)

        comparisons.append(BudgetVsActual(
            category_id=category.id,
            category_name=category.name,
            category_icon=category.icon,
            category_color=category.color,
            group_id=group.id if group else None,
            group_name=group.name if group else None,
            budget_amount=budget_amount,
            budget_cleared=budget_cleared,
            actual_amount=actual,
            projected_amount=projected,
            prev_month_amount=prev_actual,
            projected_prev_month_amount=projected_prev,
            percentage_used=percentage,
            is_recurring=is_recurring,
            end_month=budget_entry[3] if budget_entry else None,
        ))

    return sorted(comparisons, key=lambda x: float(x.actual_amount), reverse=True)




# ---------------------------------------------------------------------------
# Fork: budget groups
# ---------------------------------------------------------------------------


class BudgetGroupConflict(ValueError):
    """A category is already in another budget group."""


async def list_budget_groups(
    session: AsyncSession, workspace_id: uuid.UUID, month: Optional[date] = None
) -> list[BudgetGroup]:
    """Every group, or with ``month`` the groups whose cap holds that month."""
    result = await session.execute(
        select(BudgetGroup)
        .where(BudgetGroup.workspace_id == workspace_id)
        .order_by(BudgetGroup.name, BudgetGroup.created_at)
    )
    groups = list(result.scalars().all())
    if month is not None:
        groups = [g for g in groups if g.applies_to(month.replace(day=1))]
    return groups


async def get_budget_group(
    session: AsyncSession, group_id: uuid.UUID, workspace_id: uuid.UUID
) -> Optional[BudgetGroup]:
    result = await session.execute(
        select(BudgetGroup).where(BudgetGroup.id == group_id, BudgetGroup.workspace_id == workspace_id)
    )
    return result.scalar_one_or_none()


async def _check_group_categories(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    category_ids: list[uuid.UUID],
    group_id: Optional[uuid.UUID],
) -> list[uuid.UUID]:
    """The members, deduplicated: each a category of the workspace and in no
    other group."""
    ids = list(dict.fromkeys(category_ids))
    if not ids:
        raise ValueError("A budget group needs at least one category")
    found = set(
        (
            await session.execute(
                select(Category.id).where(Category.id.in_(ids), Category.workspace_id == workspace_id)
            )
        ).scalars()
    )
    if len(found) != len(ids):
        raise ValueError("Category not found")
    stmt = (
        select(Category.name, BudgetGroup.name)
        .join(BudgetGroupCategory, BudgetGroupCategory.category_id == Category.id)
        .join(BudgetGroup, BudgetGroup.id == BudgetGroupCategory.group_id)
        .where(BudgetGroupCategory.category_id.in_(ids))
    )
    if group_id is not None:
        stmt = stmt.where(BudgetGroupCategory.group_id != group_id)
    taken = (await session.execute(stmt)).first()
    if taken is not None:
        raise BudgetGroupConflict(f"{taken[0]} is already in the budget group {taken[1]}")
    return ids


async def create_budget_group(
    session: AsyncSession, workspace_id: uuid.UUID, user_id: uuid.UUID, data: BudgetGroupCreate
) -> BudgetGroup:
    ids = await _check_group_categories(session, workspace_id, data.category_ids, None)
    month = data.month.replace(day=1)
    group = BudgetGroup(
        user_id=user_id,
        workspace_id=workspace_id,
        name=data.name,
        amount=data.amount,
        month=month,
        is_recurring=data.is_recurring,
        end_month=_check_end_month(month, data.is_recurring, data.end_month),
        members=[BudgetGroupCategory(category_id=cat_id) for cat_id in ids],
    )
    session.add(group)
    await session.commit()
    await session.refresh(group)
    return group


async def update_budget_group(
    session: AsyncSession, group_id: uuid.UUID, workspace_id: uuid.UUID, data: BudgetGroupUpdate
) -> Optional[BudgetGroup]:
    """Changes the group in place: a category is in one group only, so a
    group is one row. Fork (owner 2026-10-17): a repeating group's new cap
    with an ``effective_month`` after its own month applies from that month
    on, as a cap row (``BudgetGroupCap``); the months before keep theirs."""
    group = await get_budget_group(session, group_id, workspace_id)
    if group is None:
        return None
    changes = data.model_dump(exclude_unset=True, exclude={"effective_month"})
    if changes.get("amount") is not None and data.effective_month and changes.get("is_recurring", group.is_recurring):
        effective = data.effective_month.replace(day=1)
        if effective > (changes.get("month") or group.month).replace(day=1):
            amount = changes.pop("amount")
            cap = next((c for c in group.caps if c.month == effective), None)
            if cap is None:
                group.caps.append(BudgetGroupCap(month=effective, amount=amount))
            else:
                cap.amount = amount
    for required in ("name", "amount", "month", "is_recurring"):
        if required in changes and changes[required] is None:
            raise ValueError(f"{required} is required")
    category_ids = changes.pop("category_ids", None)
    if category_ids is not None:
        ids = await _check_group_categories(session, workspace_id, category_ids, group.id)
        keep = {m.category_id: m for m in group.members}
        group.members = [keep.get(cat_id) or BudgetGroupCategory(category_id=cat_id) for cat_id in ids]
    month = changes["month"].replace(day=1) if changes.get("month") else group.month
    is_recurring = changes.get("is_recurring", group.is_recurring)
    end_month = changes.get("end_month", group.end_month)
    if not is_recurring and "end_month" not in changes:
        end_month = None  # a single month has no end month
    if not is_recurring:
        group.caps = []  # a single month has one cap
    changes.update(month=month, end_month=_check_end_month(month, is_recurring, end_month))
    for key, value in changes.items():
        setattr(group, key, value)
    await session.commit()
    await session.refresh(group)
    return group


async def delete_budget_group(session: AsyncSession, group_id: uuid.UUID, workspace_id: uuid.UUID) -> bool:
    group = await get_budget_group(session, group_id, workspace_id)
    if group is None:
        return False
    await session.delete(group)
    await session.commit()
    return True


async def get_budget_group_vs_actual(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    month: Optional[date] = None,
) -> list[BudgetGroupVsActual]:
    """Each group whose cap holds in the month, against the summed spending of
    its member categories (the same figures as their category rows)."""
    month_start, month_end = _month_bounds(month)
    groups = await list_budget_groups(session, workspace_id, month_start)
    if not groups:
        return []
    primary_currency = await _primary_currency(session, user_id)
    accounting_mode = await get_credit_card_accounting_mode(session)
    spending_map, projected_spending_map = await _spending_by_category(
        session, workspace_id, user_id, primary_currency, accounting_mode, month_start, month_end,
    )
    out: list[BudgetGroupVsActual] = []
    for group in groups:
        members = [str(cat_id) for cat_id in group.category_ids]
        actual = sum((spending_map.get(c, Decimal("0")) for c in members), Decimal("0"))
        projected = sum((projected_spending_map.get(c, Decimal("0")) for c in members), Decimal("0"))
        amount = group.amount_for(month_start)
        out.append(BudgetGroupVsActual(
            id=group.id,
            name=group.name,
            amount=amount,
            month=group.month,
            is_recurring=group.is_recurring,
            end_month=group.end_month,
            category_ids=group.category_ids,
            actual_amount=actual,
            projected_amount=projected,
            percentage_used=(
                round(float(projected / amount * 100), 1) if amount and amount > 0 else None
            ),
        ))
    return out


async def load_budget_plan(
    session: AsyncSession, workspace_id: uuid.UUID
) -> tuple[list[Budget], list[BudgetGroup]]:
    """Fork: every category budget and budget group of the workspace, for
    resolving month by month (the Forecast's spending estimate)."""
    budgets = list(
        (await session.execute(select(Budget).where(Budget.workspace_id == workspace_id))).scalars()
    )
    return budgets, await list_budget_groups(session, workspace_id)


def _add_months(d: date, n: int) -> date:
    """First day of the month n months after d (n may be negative)."""
    index = d.year * 12 + d.month - 1 + n
    return date(index // 12, index % 12 + 1, 1)


async def get_budget_suggestions(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    month: Optional[date] = None,
    months: int = 3,
) -> BudgetSuggestionResponse:
    """Suggest budget amounts from average spending over recent months.

    The window covers the ``months`` calendar months immediately before
    ``month`` (the target month, default: current). Any month that is not
    fully in the past yet is excluded so a partial month never skews the
    average. The suggested amount is the net spending of the window
    divided by the number of analyzed months, using the same base as the
    budget vs. actual comparison (posted PnL transactions, credit card
    accounting mode, split offsets, shared workspace shares, primary
    currency).
    """
    if not month:
        month = app_today().replace(day=1)
    target = month.replace(day=1)
    months = max(1, min(int(months), 24))
    today = app_today()

    analyzed = [
        _add_months(target, -offset)
        for offset in range(1, months + 1)
        if _add_months(_add_months(target, -offset), 1) <= today
    ]
    if not analyzed:
        return BudgetSuggestionResponse(
            month=target, months_requested=months, months_analyzed=0, suggestions=[]
        )

    window_start = min(analyzed)
    window_end = _add_months(max(analyzed), 1)

    primary_currency = await _primary_currency(session, user_id)
    viewer = await viewer_currency(session, primary_currency)
    accounting_mode = await get_credit_card_accounting_mode(session)
    report_date = reporting_date_col(accounting_mode)

    cats_result = await session.execute(
        select(Category, CategoryGroup)
        .outerjoin(CategoryGroup, Category.group_id == CategoryGroup.id)
        .where(Category.workspace_id == workspace_id)
    )
    all_categories = cats_result.all()

    net_expr = case(
        (Transaction.type == "debit", line_primary_or_amount(viewer)),
        (is_money_back(line_category_id()), -line_primary_or_amount(viewer)),
        else_=0,
    )
    window_filters = (
        Transaction.workspace_id == workspace_id,
        report_date >= window_start,
        report_date < window_end,
        report_date <= today,
        line_category_id().isnot(None),
        Transaction.status == "posted",
        counts_as_user_pnl(line_category_id()),
    )

    spending_result = await session.execute(
        with_category_lines(
            select(line_category_id(), func.sum(net_expr)).select_from(Transaction)
        )
        .where(*window_filters)
        .group_by(line_category_id())
    )
    total_by_cat: dict[str, Decimal] = {}
    for cat_uuid, net in spending_result.all():
        total_by_cat[str(cat_uuid)] = net or Decimal("0")

    # Net per category and day in SQL, rolled up to months in Python (SQLite
    # and Postgres do not share a portable month-truncation function). The
    # "has spending" check runs on the month total, so a debit and an equal
    # refund later in the same month leave that month without data.
    daily_result = await session.execute(
        with_category_lines(
            select(line_category_id(), report_date, func.sum(net_expr)).select_from(Transaction)
        )
        .where(*window_filters)
        .group_by(line_category_id(), report_date)
    )
    monthly_net: dict[tuple[str, date], Decimal] = {}
    for cat_uuid, d, net in daily_result.all():
        key = (str(cat_uuid), d.replace(day=1))
        monthly_net[key] = monthly_net.get(key, Decimal("0")) + (net or Decimal("0"))

    own_offset = await owner_split_offset_by_category(
        session,
        user_id,
        window_start,
        window_end,
        use_effective_date=accounting_mode == "accrual",
        primary_currency=primary_currency,
        workspace_id=workspace_id,
    )
    for cat_uuid, total in own_offset.items():
        if cat_uuid is None:
            continue
        cat_id = str(cat_uuid)
        net = total_by_cat.get(cat_id, Decimal("0")) - Decimal(str(total))
        total_by_cat[cat_id] = net

    from app.services._query_filters import (
        _viewer_shared_filters,
        resolve_viewer_category_map,
        viewer_shares_in_primary,
    )

    shared_where = (
        *_viewer_shared_filters(
            user_id,
            window_start,
            window_end,
            use_effective_date=accounting_mode == "accrual",
            exclude_workspace_id=workspace_id,
        ),
        counts_as_spending(Transaction.category_id),
    )
    shared_by_day_cat = await viewer_shares_in_primary(
        session,
        (report_date, Transaction.category_id),
        shared_where,
        primary_currency,
        viewer,
    )
    if shared_by_day_cat:
        shared_cat_ids = {
            cat_uuid for (_d, cat_uuid) in shared_by_day_cat if cat_uuid is not None
        }
        sugg_cat_map = await resolve_viewer_category_map(
            session, shared_cat_ids, workspace_id
        )
        for (d, cat_uuid), (_income, expense) in shared_by_day_cat.items():
            if not expense:
                continue
            mapped_cat = sugg_cat_map.get(cat_uuid) if cat_uuid is not None else None
            if mapped_cat is None:
                continue
            cat_id = str(mapped_cat.id)
            total_by_cat[cat_id] = total_by_cat.get(cat_id, Decimal("0")) + expense
            month_start = d.replace(day=1)
            key = (cat_id, month_start)
            monthly_net[key] = monthly_net.get(key, Decimal("0")) + expense

    months_with_data: dict[str, set] = {}
    for (cat_id, month_start), net in monthly_net.items():
        if net > 0:
            months_with_data.setdefault(cat_id, set()).add(month_start)

    budget_map = await _build_budget_map(session, workspace_id, target)
    divisor = Decimal(len(analyzed))

    suggestions = []
    for category, group in all_categories:
        cat_id = str(category.id)
        total = total_by_cat.get(cat_id)
        if total is None or total <= 0:
            continue
        suggested = (total / divisor).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if suggested <= 0:
            continue
        suggestions.append(BudgetSuggestion(
            category_id=category.id,
            category_name=category.name,
            category_icon=category.icon,
            category_color=category.color,
            group_id=group.id if group else None,
            group_name=group.name if group else None,
            suggested_amount=suggested,
            total_spent=total,
            months_with_data=len(months_with_data.get(cat_id, set())),
        ))

    suggestions.sort(key=lambda s: s.suggested_amount, reverse=True)
    for s in suggestions:
        s.existing_budget = str(s.category_id) in budget_map

    return BudgetSuggestionResponse(
        month=target,
        months_requested=months,
        months_analyzed=len(analyzed),
        suggestions=suggestions,
    )


async def create_budgets_batch(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    data: BudgetBatchCreate,
) -> list[Budget]:
    """Create several budgets in one transaction.

    Fails atomically: if any item conflicts with the
    (user, category, month, is_recurring) unique constraint nothing is
    written.
    """
    month = data.month.replace(day=1)
    currency = await _primary_currency(session, user_id)
    seen: set[uuid.UUID] = set()
    budgets: list[Budget] = []
    for item in data.items:
        if item.category_id in seen:
            continue
        seen.add(item.category_id)
        budgets.append(
            Budget(
                user_id=user_id,
                workspace_id=workspace_id,
                category_id=item.category_id,
                amount=item.amount,
                currency=currency,
                month=month,
                is_recurring=data.is_recurring,
            )
        )
    if not budgets:
        raise ValueError("No budgets to create")

    known = set(
        (
            await session.execute(
                select(Category.id).where(
                    Category.workspace_id == workspace_id,
                    Category.id.in_(seen),
                )
            )
        ).scalars()
    )
    if known != seen:
        raise ValueError("Category not found")

    session.add_all(budgets)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise ValueError(
            "A budget for one of these categories already exists for this month"
        )
    for budget in budgets:
        await session.refresh(budget)
    return budgets


async def copy_monthly_budgets(
    db: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    source_month: date,
    target_month: date,
    adjustment_percentage: Decimal = Decimal("0.0"),
    overwrite_existing: bool = False,
) -> list[Budget]:
    """Copy the budgets a source month resolves to into a target month.

    The source is read with the same resolution the budget screen uses
    (month override first, then the latest recurring default), across the
    whole workspace, so inherited recurring amounts are copied and adjusted
    too. Only month-specific overrides are written: recurring defaults are
    never created or changed, so the months after the target keep resolving
    the way they did before the copy.

    A category that already has a budget in the target month is left alone
    unless ``overwrite_existing`` is set. When it is, an existing override is
    updated in place (whoever in the workspace created it) instead of adding
    a second row next to it, and a category whose target month already
    resolves to the copied amount is skipped, so it stays on its recurring
    default. Adjusted amounts round half a cent up, as splits do.
    """
    source_first = source_month.replace(day=1)
    target_first = target_month.replace(day=1)
    if source_first == target_first:
        raise ValueError("source_month and target_month must be different months")

    source_map = await _build_budget_map(db, workspace_id, source_first)
    target_map = await _build_budget_map(db, workspace_id, target_first)

    overrides_result = await db.execute(
        select(Budget).where(
            Budget.workspace_id == workspace_id,
            Budget.is_recurring == False,  # noqa: E712
            Budget.month == target_first,
        )
    )
    target_overrides: dict[str, list[Budget]] = {}
    for b in overrides_result.scalars().all():
        target_overrides.setdefault(str(b.category_id), []).append(b)

    multiplier = Decimal("1.0") + (adjustment_percentage / Decimal("100.0"))
    changed: list[Budget] = []

    # A copy keeps the source limit's currency, so it is the same limit.
    for cat_id, (amount, _is_recurring, currency) in source_map.items():
        new_amount = (amount * multiplier).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if new_amount > MAX_BUDGET_AMOUNT:
            raise ValueError("Adjusted budget amount is too large")
        if cat_id in target_map and (
            not overwrite_existing
            or (target_map[cat_id][0], target_map[cat_id][2]) == (new_amount, currency)
        ):
            continue
        overrides = target_overrides.get(cat_id)
        if overrides:
            for override in overrides:
                override.amount = new_amount
                override.currency = currency
                changed.append(override)
        else:
            new_budget = Budget(
                workspace_id=workspace_id,
                user_id=user_id,
                category_id=uuid.UUID(cat_id),
                amount=new_amount,
                currency=currency,
                month=target_first,
                is_recurring=False,
            )
            db.add(new_budget)
            changed.append(new_budget)

    await db.commit()
    for b in changed:
        await db.refresh(b)
    return changed


async def get_budget_rollover_summary(
    db: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    month: date,
) -> dict:
    """End-of-month surplus or deficit per budgeted category.

    ``remaining`` is measured against the projected spend (posted spend plus
    the recurring and planned transactions still due that month), so a month
    in progress or in the future isn't reported as mostly unspent.

    Only categories with a budget that month are included, in the list and in
    the totals: ``net_surplus`` is the headroom left across the budget, not
    the whole month's result, so spending in unbudgeted categories never
    turns it into a deficit.
    """
    vs_actuals = await get_budget_vs_actual(db, workspace_id, user_id, month)
    total_budgeted = Decimal("0.00")
    total_spent = Decimal("0.00")
    total_projected = Decimal("0.00")
    categories_summary = []

    for item in vs_actuals:
        if item.budget_amount is None:
            continue
        budgeted = item.budget_amount
        spent = item.actual_amount
        projected = item.projected_amount
        remaining = budgeted - projected
        total_budgeted += budgeted
        total_spent += spent
        total_projected += projected
        categories_summary.append({
            "category_id": item.category_id,
            "category_name": item.category_name,
            "budgeted": budgeted,
            "actual_spent": spent,
            "projected_spent": projected,
            "remaining": remaining,
            "carryover_eligible": remaining > Decimal("0.00"),
        })

    return {
        "month": month.replace(day=1),
        "total_budgeted": total_budgeted,
        "total_spent": total_spent,
        "total_projected_spent": total_projected,
        "net_surplus": total_budgeted - total_projected,
        "categories": categories_summary,
    }


async def get_multi_month_forecast(
    db: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    start_month: date,
    num_months: int = 6,
) -> dict:
    items = []
    m_date = start_month.replace(day=1)

    for _ in range(num_months):
        summary = await get_budget_rollover_summary(db, workspace_id, user_id, m_date)
        items.append({
            "month": m_date,
            "projected_budget": summary["total_budgeted"],
            "projected_spend": summary["total_projected_spent"],
            "projected_variance": summary["net_surplus"],
        })
        if m_date.month == 12:
            m_date = m_date.replace(year=m_date.year + 1, month=1)
        else:
            m_date = m_date.replace(month=m_date.month + 1)

    return {
        "forecast_months": num_months,
        "items": items,
    }
