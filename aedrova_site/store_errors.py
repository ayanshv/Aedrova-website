"""Shared ledger exceptions without circular imports."""


class Denied(ValueError):
    pass


class RunBusy(Denied):
    """A concurrent run or inference is holding capacity temporarily."""


class BudgetExhausted(Denied):
    """The workspace's AI budget or allowance for the period is used up."""


class ShortOfBudget(Denied):
    """This one request costs more than the AI that remains; smaller requests may still fit."""


class BudgetDenied(BudgetExhausted):
    """A period or capacity window from the budgets module is used up."""
