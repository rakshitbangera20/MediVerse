
from flask import Flask, render_template, request, session, redirect, url_for
import secrets
import json
import urllib.request
import urllib.error
from pymongo import MongoClient
from dotenv import load_dotenv
from werkzeug.security import generate_password_hash, check_password_hash
from bson.objectid import ObjectId
import os
import re

# ============================================================
# LOAD ENVIRONMENT VARIABLES
# ============================================================
load_dotenv()

# ============================================================
# FLASK APP
# ============================================================
app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY", "mediverse-secret-key")

# ============================================================
# CSRF TOKEN
# ============================================================
@app.before_request
def ensure_csrf_token():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)


@app.context_processor
def inject_csrf_token():
    return {
        "csrf_token": session.get("csrf_token", "")
    }


# ============================================================
# MONGODB CONNECTION
# ============================================================
mongo_uri = os.getenv("MONGO_URI")

if not mongo_uri:
    raise RuntimeError("MONGO_URI is missing. Please configure it.")

client = MongoClient(mongo_uri, serverSelectionTimeoutMS=10000)

try:
    client.admin.command("ping")
    print("MongoDB connected successfully!")
except Exception as e:
    print("MongoDB connection failed:", e)

db = client["mediverse"]

users = db["users"]
donors = db["donors"]
doctors = db["doctors"]
hospitals = db["hospitals"]
appointments = db["appointments"]


# ============================================================
# HELPER: NORMALIZE DOCTOR NAME
# ============================================================
def normalize_doctor_name(name):
    name = (name or "").strip().lower()
    name = re.sub(r"^dr\.?\s*", "", name)
    name = re.sub(r"\s+", " ", name)
    return name


# ============================================================
# RESEND EMAIL NOTIFICATION HELPER
# ============================================================
def send_appointment_status_email(appointment_record, status):
    """Send appointment status email using Resend API."""

    api_key = os.getenv("RESEND_API_KEY")
    sender = os.getenv("RESEND_FROM_EMAIL")

    if not api_key or not sender:
        print(
            "Appointment email not sent: "
            "RESEND_API_KEY or RESEND_FROM_EMAIL is missing."
        )
        return False

    try:
        patient = users.find_one({
            "_id": ObjectId(appointment_record["user_id"])
        })
    except Exception as e:
        print("Unable to find patient for email:", e)
        return False

    if not patient or not patient.get("email"):
        print("Appointment email not sent: patient email not found.")
        return False

    patient_email = patient["email"].strip()

    patient_name = patient.get(
        "name",
        appointment_record.get("patient_name", "Patient")
    )

    doctor_name = appointment_record.get("doctor_name", "your doctor")
    appointment_date = appointment_record.get("date", "Not specified")
    appointment_time = appointment_record.get("time", "Not specified")

    if status == "Accepted":
        subject = "Your MediVerse Appointment Has Been Accepted"

        message_text = (
            f"Dear {patient_name},\n\n"
            f"Good news! Your appointment has been accepted "
            f"by Dr. {doctor_name}.\n\n"
            f"Appointment Date: {appointment_date}\n"
            f"Appointment Time: {appointment_time}\n"
            "Status: Accepted\n\n"
            "Thank you for choosing MediVerse.\n"
            "MediVerse Healthcare Team"
        )

    else:
        subject = "Update on Your MediVerse Appointment"

        message_text = (
            f"Dear {patient_name},\n\n"
            f"We are sorry to inform you that your appointment "
            f"with Dr. {doctor_name} has been rejected.\n\n"
            f"Appointment Date: {appointment_date}\n"
            f"Appointment Time: {appointment_time}\n"
            "Status: Rejected\n\n"
            "You may log in to MediVerse to book another appointment.\n"
            "MediVerse Healthcare Team"
        )

    email_data = {
        "from": sender,
        "to": [patient_email],
        "subject": subject,
        "text": message_text
    }

    request_data = json.dumps(email_data).encode("utf-8")

    email_request = urllib.request.Request(
        "https://api.resend.com/emails",
        data=request_data,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "MediVerse/1.0",
            "Accept": "application/json"
       },
    )

    try:
        print("Resend URL:", email_request.full_url)
        with urllib.request.urlopen(
            email_request,
            timeout=20
        ) as response:

            response_data = json.loads(
                response.read().decode("utf-8")
            )

            print(
                f"Appointment {status.lower()} email accepted by "
                f"Resend for {patient_email}. "
                f"Email ID: {response_data.get('id')}"
            )

            return True

    except urllib.error.HTTPError as e:
        error_details = e.read().decode("utf-8", errors="replace")
        print(
            "Resend email API error:",
            e.code,
            error_details
        )
        return False

    except Exception as e:
        print("Appointment email sending failed:", e)
        return False


# ============================================================
# HOME
# ============================================================
@app.route("/")
def home():
    return render_template("home.html")


# ============================================================
# REGISTER
# ============================================================
@app.route("/register", methods=["GET", "POST"])
def register():

    if request.method == "POST":

        name = request.form["name"].strip()
        email = request.form["email"].strip()
        password = request.form["password"]
        phone = request.form["phone"].strip()
        role = request.form["role"]
        specialization = request.form.get(
            "specialization", ""
        ).strip()

        existing_user = users.find_one({"email": email})

        if existing_user:
            return "Email already registered!"

        if role == "doctor" and not specialization:
            return "Please select your specialization!"

        hashed_password = generate_password_hash(password)

        user_data = {
            "name": name,
            "email": email,
            "password": hashed_password,
            "phone": phone,
            "role": role
        }

        if role == "doctor":
            user_data["specialization"] = specialization

        user_result = users.insert_one(user_data)

        if role == "doctor":
            doctors.update_one(
                {"user_id": str(user_result.inserted_id)},
                {
                    "$set": {
                        "name": name,
                        "specialization": specialization,
                        "phone": phone,
                        "city": "",
                        "hospital": "",
                        "location": "",
                        "availability": "Available",
                        "user_id": str(user_result.inserted_id)
                    }
                },
                upsert=True
            )

        return redirect(url_for("login"))

    return render_template("register.html")


# ============================================================
# LOGIN
# ============================================================
@app.route("/login", methods=["GET", "POST"])
def login():

    error = None

    if request.method == "POST":

        email = request.form.get("email", "").strip()
        password = request.form.get("password", "")

        user = users.find_one({"email": email})

        if user and check_password_hash(user["password"], password):

            session["user_id"] = str(user["_id"])
            session["name"] = user["name"]
            session["role"] = user["role"]

            return redirect(url_for("dashboard"))

        error = "Email or password is invalid."

    return render_template("login.html", error=error)


# ============================================================
# DASHBOARD
# ============================================================
@app.route("/dashboard")
def dashboard():

    if "user_id" not in session:
        return redirect(url_for("login"))

    if session.get("role") == "admin":

        total_users = users.count_documents({})
        total_doctors = doctors.count_documents({})
        total_hospitals = hospitals.count_documents({})
        total_donors = donors.count_documents({})
        total_appointments = appointments.count_documents({})

        recent_appointments = list(
            appointments.find().sort("_id", -1).limit(5)
        )

        return render_template(
            "admin_dashboard.html",
            name=session["name"],
            total_users=total_users,
            total_doctors=total_doctors,
            total_hospitals=total_hospitals,
            total_donors=total_donors,
            total_appointments=total_appointments,
            recent_appointments=recent_appointments
        )

    return render_template(
        "dashboard.html",
        name=session["name"],
        role=session["role"]
    )


# ============================================================
# DONOR REGISTRATION / PROFILE
# ============================================================
@app.route("/donor", methods=["GET", "POST"])
def donor():

    if "user_id" not in session:
        return redirect(url_for("login"))

    user_id = session["user_id"]

    if request.method == "POST":

        name = request.form["name"].strip()
        blood_group = request.form["blood_group"].strip()
        phone = request.form["phone"].strip()
        city = request.form["city"].strip()
        location = request.form["location"].strip()
        availability = request.form["availability"].strip()

        if availability not in ["Available", "Not Available"]:
            return "Invalid availability status!"

        donor_data = {
            "name": name,
            "blood_group": blood_group,
            "phone": phone,
            "city": city,
            "location": location,
            "availability": availability,
            "user_id": user_id
        }

        donors.update_one(
            {"user_id": user_id},
            {"$set": donor_data},
            upsert=True
        )

        return redirect(url_for("donor", registered="1"))

    donor_record = donors.find_one({"user_id": user_id})

    donor_page = render_template(
        "donor.html",
        donor=donor_record
    )

    if request.args.get("registered") == "1":

        success_banner = """
        <div role="alert" style="
            max-width: 900px;
            margin: 20px auto;
            padding: 16px 20px;
            border: 1px solid #a7e2bd;
            border-radius: 10px;
            background: #eaf8ef;
            color: #176b35;
            font-family: Arial, sans-serif;
            font-size: 16px;
            text-align: center;
        ">
            <strong>✓ Blood Donor Registration Successful!</strong><br>
            Thank you for registering as a blood donor.
        </div>
        """

        body_match = re.search(
            r"<body\b[^>]*>",
            donor_page,
            flags=re.IGNORECASE
        )

        if body_match:
            insert_at = body_match.end()
            donor_page = (
                donor_page[:insert_at]
                + success_banner
                + donor_page[insert_at:]
            )
        else:
            donor_page = success_banner + donor_page

    return donor_page


# ============================================================
# UPDATE DONOR AVAILABILITY
# ============================================================
@app.route("/update-donor-availability", methods=["POST"])
def update_donor_availability():

    if "user_id" not in session:
        return redirect(url_for("login"))

    availability = request.form.get(
        "availability", ""
    ).strip()

    if availability not in ["Available", "Not Available"]:
        return "Invalid availability status!"

    result = donors.update_one(
        {"user_id": session["user_id"]},
        {"$set": {"availability": availability}}
    )

    if result.matched_count == 0:
        return "Donor profile not found! Please register first."

    return redirect(url_for("donor"))


# ============================================================
# SEARCH DONOR
# ============================================================
@app.route("/search-donor", methods=["GET", "POST"])
def search_donor():

    if "user_id" not in session:
        return redirect(url_for("login"))

    donors_list = []

    if request.method == "POST":

        blood_group = request.form["blood_group"].strip()
        city = request.form["city"].strip()

        donors_list = list(
        donors.find({
        "blood_group": blood_group,
        "city": {
            "$regex": "^" + re.escape(city) + "$",
            "$options": "i"
        },
        "availability": "Available"
        })
    )

    return render_template(
        "donor_search.html",
        donors=donors_list
    )


# ============================================================
# DOCTOR REGISTRATION / PROFILE
# ============================================================
@app.route("/doctor", methods=["GET", "POST"])
def doctor():

    if "user_id" not in session:
        return redirect(url_for("login"))

    if session.get("role") != "doctor":
        return "Access denied! Only doctor accounts can manage doctor profiles."

    user_id = session["user_id"]

    if request.method == "POST":

        name = request.form["name"].strip()
        specialization = request.form["specialization"].strip()
        phone = request.form["phone"].strip()
        city = request.form["city"].strip()
        hospital = request.form["hospital"].strip()
        location = request.form["location"].strip()
        availability = request.form.get(
            "availability", "Available"
        ).strip()

        if availability not in ["Available", "Not Available"]:
            return "Invalid availability status!"

        doctor_data = {
            "name": name,
            "specialization": specialization,
            "phone": phone,
            "city": city,
            "hospital": hospital,
            "location": location,
            "availability": availability,
            "user_id": user_id
        }

        doctors.update_one(
            {"user_id": user_id},
            {"$set": doctor_data},
            upsert=True
        )

        try:
            users.update_one(
                {"_id": ObjectId(user_id)},
                {
                    "$set": {
                        "name": name,
                        "phone": phone,
                        "specialization": specialization
                    }
                }
            )
        except Exception:
            pass

        session["name"] = name

        return render_template(
            "doctor.html",
            success=True,
            doctor=doctor_data
        )

    doctor_record = doctors.find_one({"user_id": user_id})

    return render_template(
        "doctor.html",
        doctor=doctor_record
    )


# ============================================================
# UPDATE DOCTOR AVAILABILITY
# ============================================================
@app.route("/update-doctor-availability", methods=["POST"])
def update_doctor_availability():

    if "user_id" not in session:
        return redirect(url_for("login"))

    if session.get("role") != "doctor":
        return "Access denied! Only doctors can update availability."

    availability = request.form.get(
        "availability", ""
    ).strip()

    if availability not in ["Available", "Not Available"]:
        return "Invalid availability status!"

    result = doctors.update_one(
        {"user_id": session["user_id"]},
        {"$set": {"availability": availability}}
    )

    if result.matched_count == 0:
        return "Doctor profile not found! Please complete your doctor profile first."

    return redirect(url_for("doctor"))


# ============================================================
# SEARCH DOCTOR
# ============================================================
@app.route("/search-doctor", methods=["GET", "POST"])
def search_doctor():

    if "user_id" not in session:
        return redirect(url_for("login"))

    doctors_list = []

    if request.method == "POST":

        specialization = request.form.get(
            "specialization", ""
        ).strip()

        city = request.form.get("city", "").strip()

        query = {
            "specialization": {
                "$regex": "^" + re.escape(specialization) + "$",
                "$options": "i"
            },
            "city": {
                "$regex": "^" + re.escape(city) + "$",
                "$options": "i"
            },
            "availability": {
                "$regex": "^Available$",
                "$options": "i"
            }
        }

        doctors_list = list(
            doctors.find(query).sort("name", 1)
        )

    return render_template(
        "doctor_search.html",
        doctors=doctors_list
    )


# ============================================================
# HOSPITAL REGISTRATION
# ============================================================

@app.route("/hospital", methods=["GET", "POST"])
def hospital():

    if "user_id" not in session:
        return redirect(url_for("login"))

    if request.method == "POST":

        name = request.form["name"].strip()
        phone = request.form["phone"].strip()
        city = request.form["city"].strip()
        address = request.form["address"].strip()
        location = request.form["location"].strip()
        emergency = request.form["emergency"].strip()

        hospitals.insert_one({
            "name": name,
            "phone": phone,
            "city": city,
            "address": address,
            "location": location,
            "emergency": emergency,
            "user_id": session["user_id"]
        })

        return redirect(url_for("hospital", registered="1"))

    success = request.args.get("registered") == "1"

    return render_template(
        "hospital.html",
        success=success
    )


# ============================================================
# SEARCH HOSPITAL
# ============================================================
@app.route("/search-hospital", methods=["GET", "POST"])
def search_hospital():

    if "user_id" not in session:
        return redirect(url_for("login"))

    hospitals_list = []

    if request.method == "POST":

        city = request.form["city"].strip()

        hospitals_list = list(
        hospitals.find({
        "city": {
            "$regex": "^" + re.escape(city) + "$",
            "$options": "i"
            }
        })
    )
        
    return render_template(
        "hospital_search.html",
        hospitals=hospitals_list
    )


# ============================================================
# APPOINTMENT BOOKING
# ============================================================
@app.route("/appointment", methods=["GET", "POST"])
def appointment():

    if "user_id" not in session:
        return redirect(url_for("login"))

    success = None
    error = None

    if request.method == "POST":

        patient_name = request.form.get(
            "patient_name", ""
        ).strip()

        phone = request.form.get("phone", "").strip()

        entered_doctor_name = request.form.get(
            "doctor_name", ""
        ).strip()

        date = request.form.get("date", "").strip()
        time = request.form.get("time", "").strip()

        normalized_entered_name = normalize_doctor_name(
            entered_doctor_name
        )

        doctor_record = None

        if normalized_entered_name:

            for registered_doctor in doctors.find():

                if normalize_doctor_name(
                    registered_doctor.get("name", "")
                ) == normalized_entered_name:

                    doctor_record = registered_doctor
                    break

        if not doctor_record:

            error = (
                "Doctor not found! Please enter the registered "
                "doctor's name correctly."
            )

        elif not doctor_record.get("user_id"):

            error = (
                "This doctor's account is not properly linked. "
                "Please contact the administrator."
            )

        elif not all([
            patient_name,
            phone,
            date,
            time
        ]):

            error = "Please fill in all appointment details."

        else:

            try:
                appointments.insert_one({
                    "patient_name": patient_name,
                    "phone": phone,
                    "doctor_name": doctor_record.get("name", ""),
                    "doctor_user_id": doctor_record.get("user_id"),
                    "specialization": doctor_record.get(
                        "specialization", ""
                    ),
                    "date": date,
                    "time": time,
                    "status": "Booked",
                    "user_id": session["user_id"]
                })

                success = "Appointment booked successfully!"

            except Exception as e:
                print("Appointment booking error:", e)
                error = (
                    "Unable to book the appointment. "
                    "Please try again."
                )

    return render_template(
        "appointment.html",
        success=success,
        error=error
    )


# ============================================================
# MY APPOINTMENTS
# ============================================================
@app.route("/my-appointments")
def my_appointments():

    if "user_id" not in session:
        return redirect(url_for("login"))

    appointments_list = list(
        appointments.find({
            "user_id": session["user_id"]
        }).sort("_id", -1)
    )

    return render_template(
        "my_appointments.html",
        appointments=appointments_list
    )


# ============================================================
# CANCEL APPOINTMENT
# ============================================================
@app.route("/cancel-appointment/<appointment_id>")
def cancel_appointment(appointment_id):

    if "user_id" not in session:
        return redirect(url_for("login"))

    try:
        appointments.update_one(
            {
                "_id": ObjectId(appointment_id),
                "user_id": session["user_id"],
                "status": "Booked"
            },
            {
                "$set": {"status": "Cancelled"}
            }
        )

    except Exception:
        return "Invalid appointment ID!"

    return redirect(url_for("my_appointments"))


# ============================================================
# DOCTOR APPOINTMENTS
# ============================================================
@app.route("/doctor-appointments")
def doctor_appointments():

    if "user_id" not in session:
        return redirect(url_for("login"))

    if session.get("role") != "doctor":
        return "Access denied! Only doctors can view appointments."

    doctor_user_id = session["user_id"]

    doctor_profile = doctors.find_one({
        "user_id": doctor_user_id
    })

    doctor_name = (
        doctor_profile.get("name")
        if doctor_profile
        else session.get("name", "")
    )

    appointments_list = []

    for appointment_record in appointments.find().sort("_id", -1):

        linked_doctor_id = appointment_record.get(
            "doctor_user_id"
        )

        if linked_doctor_id:

            if linked_doctor_id == doctor_user_id:
                appointments_list.append(appointment_record)

        elif normalize_doctor_name(
            appointment_record.get("doctor_name", "")
        ) == normalize_doctor_name(doctor_name):

            appointments_list.append(appointment_record)

    return render_template(
        "doctor_appointments.html",
        appointments=appointments_list
    )


# ============================================================
# ACCEPT / REJECT APPOINTMENT
# ============================================================
@app.route(
    "/update-appointment/<appointment_id>/<status>",
    methods=["POST"]
)
def update_appointment(appointment_id, status):

    if "user_id" not in session:
        return redirect(url_for("login"))

    if session.get("role") != "doctor":
        return "Access denied!", 403

    submitted_token = request.form.get("csrf_token")
    session_token = session.get("csrf_token")

    if not session_token or not submitted_token:
        return (
            "Invalid security token. Please refresh the page.",
            400
        )

    if not secrets.compare_digest(
        submitted_token,
        session_token
    ):
        return (
            "Invalid security token. Please refresh the page.",
            400
        )

    if status not in ["Accepted", "Rejected"]:
        return "Invalid appointment status!", 400

    try:

        appointment_record = appointments.find_one({
            "_id": ObjectId(appointment_id)
        })

        if not appointment_record:
            return "Appointment not found!", 404

        doctor_user_id = session["user_id"]

        doctor_profile = doctors.find_one({
            "user_id": doctor_user_id
        })

        doctor_name = (
            doctor_profile.get("name")
            if doctor_profile
            else session.get("name", "")
        )

        linked_doctor_id = appointment_record.get(
            "doctor_user_id"
        )

        if linked_doctor_id:

            if linked_doctor_id != doctor_user_id:
                return (
                    "Access denied! This appointment belongs "
                    "to another doctor.",
                    403
                )

        elif normalize_doctor_name(
            appointment_record.get("doctor_name", "")
        ) != normalize_doctor_name(doctor_name):

            return (
                "Access denied! This appointment belongs "
                "to another doctor.",
                403
            )

        if appointment_record.get("status") != "Booked":
            return "This appointment has already been processed."

        update_result = appointments.update_one(
            {
                "_id": ObjectId(appointment_id),
                "status": "Booked"
            },
            {
                "$set": {"status": status}
            }
        )

        if update_result.modified_count == 1:

            # Email failure will not undo the appointment update.
            send_appointment_status_email(
                appointment_record,
                status
            )

        else:
            return "This appointment has already been processed."

    except Exception as e:

        print("Appointment update error:", e)
        return "Unable to update appointment."

    return redirect(url_for("doctor_appointments"))


# ============================================================
# MAP
# ============================================================
@app.route("/map")
def map():

    if "user_id" not in session:
        return redirect(url_for("login"))

    doctors_list = list(
        doctors.find(
            {},
            {
                "_id": 0,
                "name": 1,
                "specialization": 1,
                "phone": 1,
                "hospital": 1,
                "city": 1,
                "location": 1,
                "availability": 1
            }
        )
    )

    hospitals_list = list(
        hospitals.find(
            {},
            {
                "_id": 0,
                "name": 1,
                "phone": 1,
                "city": 1,
                "address": 1,
                "location": 1,
                "emergency": 1
            }
        )
    )

    donors_list = list(
        donors.find(
            {},
            {
                "_id": 0,
                "name": 1,
                "blood_group": 1,
                "phone": 1,
                "city": 1,
                "location": 1,
                "availability": 1
            }
        )
    )

    return render_template(
        "map.html",
        doctors=doctors_list,
        hospitals=hospitals_list,
        donors=donors_list
    )


# ============================================================
# ADMIN USER MANAGEMENT
# ============================================================
@app.route("/admin-users")
def admin_users():

    if "user_id" not in session:
        return redirect(url_for("login"))

    if session.get("role") != "admin":
        return "Access denied! Only admin can manage users."

    users_list = list(
        users.find(
            {},
            {"password": 0}
        ).sort("_id", -1)
    )

    return render_template(
        "admin_users.html",
        users=users_list
    )


# ============================================================
# DELETE USER
# ============================================================
@app.route("/delete-user/<user_id>")
def delete_user(user_id):

    if "user_id" not in session:
        return redirect(url_for("login"))

    if session.get("role") != "admin":
        return "Access denied! Only admin can delete users."

    if user_id == session["user_id"]:
        return "Admin cannot delete their own account!"

    try:
        users.delete_one({
            "_id": ObjectId(user_id)
        })

    except Exception:
        return "Invalid user ID!"

    return redirect(url_for("admin_users"))


# ============================================================
# ADMIN DOCTOR MANAGEMENT
# ============================================================
@app.route("/admin-doctors")
def admin_doctors():

    if "user_id" not in session:
        return redirect(url_for("login"))

    if session.get("role") != "admin":
        return "Access denied! Only admin can manage doctors."

    search = request.args.get("search", "").strip()

    query = {}

    if search:

        safe_search = re.escape(search)

        query = {
            "$or": [
                {
                    "name": {
                        "$regex": safe_search,
                        "$options": "i"
                    }
                },
                {
                    "specialization": {
                        "$regex": safe_search,
                        "$options": "i"
                    }
                },
                {
                    "city": {
                        "$regex": safe_search,
                        "$options": "i"
                    }
                }
            ]
        }

    doctors_list = list(
        doctors.find(query).sort("_id", -1)
    )

    return render_template(
        "admin_doctors.html",
        doctors=doctors_list,
        search=search
    )


# ============================================================
# DELETE DOCTOR
# ============================================================
@app.route("/delete-doctor/<doctor_id>")
def delete_doctor(doctor_id):

    if "user_id" not in session:
        return redirect(url_for("login"))

    if session.get("role") != "admin":
        return "Access denied! Only admin can manage doctors."

    try:

        doctor_record = doctors.find_one({
            "_id": ObjectId(doctor_id)
        })

        if not doctor_record:
            return "Doctor not found!"

        doctors.delete_one({
            "_id": ObjectId(doctor_id)
        })

    except Exception:
        return "Invalid doctor ID!"

    return redirect(url_for("admin_doctors"))


# ============================================================
# ADMIN HOSPITAL MANAGEMENT
# ============================================================
@app.route("/admin-hospitals")
def admin_hospitals():

    if "user_id" not in session:
        return redirect(url_for("login"))

    if session.get("role") != "admin":
        return "Access denied! Only admin can manage hospitals."

    search = request.args.get("search", "").strip()

    query = {}

    if search:

        safe_search = re.escape(search)

        query = {
            "$or": [
                {
                    "name": {
                        "$regex": safe_search,
                        "$options": "i"
                    }
                },
                {
                    "city": {
                        "$regex": safe_search,
                        "$options": "i"
                    }
                },
                {
                    "address": {
                        "$regex": safe_search,
                        "$options": "i"
                    }
                }
            ]
        }

    hospitals_list = list(
        hospitals.find(query).sort("_id", -1)
    )

    return render_template(
        "admin_hospitals.html",
        hospitals=hospitals_list,
        search=search
    )


# ============================================================
# DELETE HOSPITAL
# ============================================================
@app.route("/delete-hospital/<hospital_id>")
def delete_hospital(hospital_id):

    if "user_id" not in session:
        return redirect(url_for("login"))

    if session.get("role") != "admin":
        return "Access denied! Only admin can manage hospitals."

    try:

        hospital_record = hospitals.find_one({
            "_id": ObjectId(hospital_id)
        })

        if not hospital_record:
            return "Hospital not found!"

        hospitals.delete_one({
            "_id": ObjectId(hospital_id)
        })

    except Exception:
        return "Invalid hospital ID!"

    return redirect(url_for("admin_hospitals"))


# ============================================================
# ADMIN DONOR MANAGEMENT
# ============================================================
@app.route("/admin-donors")
def admin_donors():

    if "user_id" not in session:
        return redirect(url_for("login"))

    if session.get("role") != "admin":
        return "Access denied! Only admin can manage donors."

    search = request.args.get("search", "").strip()

    query = {}

    if search:

        safe_search = re.escape(search)

        query = {
            "$or": [
                {
                    "name": {
                        "$regex": safe_search,
                        "$options": "i"
                    }
                },
                {
                    "blood_group": {
                        "$regex": safe_search,
                        "$options": "i"
                    }
                },
                {
                    "city": {
                        "$regex": safe_search,
                        "$options": "i"
                    }
                }
            ]
        }

    donors_list = list(
        donors.find(query).sort("_id", -1)
    )

    return render_template(
        "admin_donors.html",
        donors=donors_list,
        search=search
    )


# ============================================================
# DELETE DONOR
# ============================================================
@app.route("/delete-donor/<donor_id>")
def delete_donor(donor_id):

    if "user_id" not in session:
        return redirect(url_for("login"))

    if session.get("role") != "admin":
        return "Access denied! Only admin can manage donors."

    try:

        donor_record = donors.find_one({
            "_id": ObjectId(donor_id)
        })

        if not donor_record:
            return "Donor not found!"

        donors.delete_one({
            "_id": ObjectId(donor_id)
        })

    except Exception:
        return "Invalid donor ID!"

    return redirect(url_for("admin_donors"))


# ============================================================
# ADMIN APPOINTMENT MANAGEMENT
# ============================================================
@app.route("/admin-appointments")
def admin_appointments():

    if "user_id" not in session:
        return redirect(url_for("login"))

    if session.get("role") != "admin":
        return "Access denied! Only admin can manage appointments."

    search = request.args.get("search", "").strip()
    status = request.args.get("status", "").strip()

    conditions = []

    if search:

        safe_search = re.escape(search)

        conditions.append({
            "$or": [
                {
                    "patient_name": {
                        "$regex": safe_search,
                        "$options": "i"
                    }
                },
                {
                    "doctor_name": {
                        "$regex": safe_search,
                        "$options": "i"
                    }
                }
            ]
        })

    if status:
        conditions.append({"status": status})

    query = (
        {"$and": conditions}
        if conditions
        else {}
    )

    appointments_list = list(
        appointments.find(query).sort("_id", -1)
    )

    return render_template(
        "admin_appointments.html",
        appointments=appointments_list,
        search=search,
        status=status
    )


# ============================================================
# DELETE APPOINTMENT
# ============================================================
@app.route("/delete-appointment/<appointment_id>")
def delete_appointment(appointment_id):

    if "user_id" not in session:
        return redirect(url_for("login"))

    if session.get("role") != "admin":
        return "Access denied! Only admin can manage appointments."

    try:

        appointment_record = appointments.find_one({
            "_id": ObjectId(appointment_id)
        })

        if not appointment_record:
            return "Appointment not found!"

        appointments.delete_one({
            "_id": ObjectId(appointment_id)
        })

    except Exception:
        return "Invalid appointment ID!"

    return redirect(url_for("admin_appointments"))


# ============================================================
# LOGOUT
# ============================================================
@app.route("/logout")
def logout():

    session.clear()

    return redirect(url_for("login"))


# ============================================================
# RUN APPLICATION
# ============================================================
if __name__ == "__main__":
    app.run(
        host="127.0.0.1",
        port=5000,
        debug=False
    )
