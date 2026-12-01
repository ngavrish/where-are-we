from behave import given, then, when


@given("a user has logged in")
def api_user_logged_in(context):
    context.session = "api-session"


@when("the cart is submitted")
def submit_cart(context):
    context.submitted = True


@then("the order is accepted")
def order_accepted(context):
    if not context.submitted:
        raise AssertionError('assert context.submitted')


@given("the payment has been fully captured")
def payment_fully_captured(context):
    context.payment = "captured"
