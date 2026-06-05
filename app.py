from flask import Flask, render_template, request, redirect, session
from flask_sqlalchemy import SQLAlchemy
from datetime import datetime


app = Flask(__name__)
app.secret_key = "mysecretkey"

app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///database.db'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

db = SQLAlchemy(app)

class User(db.Model):
    id = db.Column(db.Integer, primary_key=True)

    username = db.Column(
        db.String(50),
        unique=True,
        nullable=False
    )

    password = db.Column(
        db.String(200),
        nullable=False
    )

class Transaction(db.Model):
    id = db.Column(db.Integer, primary_key=True)

    user_id = db.Column(

    db.Integer,
    db.ForeignKey("user.id")
    )
    description = db.Column(db.String(100))
    amount = db.Column(db.Float)
    category = db.Column(db.String(50))
    type = db.Column(db.String(20))
    date = db.Column(db.String(20))
    

@app.route("/clear")
def clear_data():
    Transaction.query.delete()
    db.session.commit()
    return redirect("/")

@app.route("/")
def home():

    if "user_id" not in session:
        return redirect("/login")
    search = request.args.get("search", "")
    category = request.args.get("category", "")

    query = Transaction.query.filter_by(
        user_id = session["user_id"]
    )

    if search:
        query = query.filter(
            Transaction.description.contains(search)
        )

    if category:
        query = query.filter(
            Transaction.category == category
        )

    transactions = query.all()

    total_income = 0
    total_expense = 0

    for transaction in transactions:
        if transaction.type == "Income":
            total_income += transaction.amount
        else:
            total_expense += transaction.amount

    balance = total_income - total_expense

    food = 0
    travel = 0
    shopping = 0
    study = 0

    for transaction in transactions:

        if transaction.type == "Expense":

            if transaction.category == "Food":
                food += transaction.amount

            elif transaction.category == "Travel":
                travel += transaction.amount

            elif transaction.category == "Shopping":
                shopping += transaction.amount

            elif transaction.category == "Study":
                study += transaction.amount

    monthly_expense = {
        "Jan": 0,
        "Feb": 0,
        "Mar": 0,
        "Apr": 0,
        "May": 0,
        "Jun": 0,
        "Jul": 0,
        "Aug": 0,
        "Sep": 0,
        "Oct": 0,
        "Nov": 0,
        "Dec": 0
    }

    for transaction in transactions:

        if transaction.type == "Expense" and transaction.date:

            month = datetime.strptime(
                transaction.date,
                "%Y-%m-%d"
            ).strftime("%b")

            monthly_expense[month] += transaction.amount
    return render_template(
        "index.html",
        transactions=transactions,
        total_income=total_income,
        total_expense=total_expense,
        balance=balance,
        food=food,
        travel=travel,
        shopping=shopping,
        study=study,
        monthly_expense=monthly_expense
    )
@app.route("/signup", methods=["GET", "POST"])
def signup():

    if request.method == "POST":

        username = request.form["username"]
        password = request.form["password"]

        existing_user = User.query.filter_by(
            username=username
        ).first()

        if existing_user:
            return "Username already exists"

        user = User(
            username=username,
            password=password
        )

        db.session.add(user)
        db.session.commit()

        return redirect("/login")

    return render_template("signup.html")

@app.route("/login", methods=["GET", "POST"])
def login():

    if request.method == "POST":

        username = request.form["username"]
        password = request.form["password"]

        user = User.query.filter_by(
            username=username,
            password=password
        ).first()

        if user:

            session["user_id"] = user.id

            return redirect("/")

        return "Invalid Credentials"

    return render_template("login.html")

@app.route("/logout")
def logout():

    session.pop("user_id", None)

    return redirect("/login")

@app.route("/add", methods=["POST"])
def add_transaction():

    description = request.form["description"]
    amount = float(request.form["amount"])
    category = request.form["category"]
    transaction_type = request.form["type"]
    date = request.form["date"]

    new_transaction = Transaction(
    user_id=session["user_id"],
    description=description,
    amount=amount,
    category=category,
    type=transaction_type,
    date=date
)

    db.session.add(new_transaction)
    db.session.commit()

    return redirect("/")

@app.route("/edit/<int:id>")
def edit_transaction(id):

    transaction = Transaction.query.get(id)
    return render_template(
        "edit.html",
        transaction=transaction
    )

@app.route("/update/<int:id>", methods=["POST"])
def update_transaction(id):

    transaction = Transaction.query.get(id)

    transaction.description = request.form["description"]
    transaction.amount = float(request.form["amount"])

    db.session.commit()

    return redirect("/")

@app.route("/delete/<int:id>")
def delete_transaction(id):

    transaction = Transaction.query.get(id)
    db.session.delete(transaction)
    db.session.commit()
    return redirect("/")

if __name__ == "__main__":
    with app.app_context():
        db.create_all()

    app.run(debug=True)