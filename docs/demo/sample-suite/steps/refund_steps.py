from behave import given, then, when


@given("the invoice is settled")
def invoice_settled(context):
    context.invoice_state = "settled"


@when("they request a refund")
def request_refund(context):
    if context.invoice_state != "settled":
        raise AssertionError('assert context.invoice_state == "settled"')
    context.refund = "queued"


@then("the refund is queued")
def refund_queued(context):
    if context.refund != "queued":
        raise AssertionError('assert context.refund == "queued"')


@given("the payment has been captured")
def payment_captured(context):
    context.payment = "captured"
