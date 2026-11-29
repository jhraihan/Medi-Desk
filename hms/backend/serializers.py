import secrets
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.contrib.auth.password_validation import validate_password
from django.db import models, transaction
from django.utils import timezone
from django.utils.text import slugify
from rest_framework import serializers
from rest_framework.exceptions import AuthenticationFailed
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer

from .models import (
    Appointment,
    AuditLog,
    Bill,
    BillItem,
    BloodRequest,
    CareContact,
    Department,
    Doctor,
    DoctorSchedule,
    DocumentAccessLog,
    DocumentShare,
    DonationRecord,
    Donor,
    DonorResponse,
    LabTest,
    MedicalDocument,
    MedicationDose,
    MedicationSchedule,
    Medicine,
    MedicineStock,
    Notification,
    Patient,
    Payment,
    Prescription,
    PrescriptionMedicine,
    TestOrder,
    User,
)
from .permissions import role_of
from .security import clear_failures, is_locked_out, lockout_message
from .services import recompute_bill, usable_stock

AWAITING_APPROVAL_MESSAGE = (
    'Your account is waiting for an administrator to approve it. '
    'You can sign in as soon as it is approved.')


class LoginSerializer(TokenObtainPairSerializer):
    """Says why a locked or not-yet-approved account is refused, instead of the generic reply."""

    def validate(self, attrs):
        username = attrs.get(self.username_field)
        if is_locked_out(username):
            raise AuthenticationFailed(lockout_message(), code='locked_out')
        try:
            return super().validate(attrs)
        except AuthenticationFailed:
            # Only someone who knows the password learns the account is pending.
            pending = User.objects.filter(username=username, awaiting_approval=True, is_active=False).first()
            if pending and pending.check_password(attrs.get('password') or ''):
                clear_failures(username)
                raise AuthenticationFailed(AWAITING_APPROVAL_MESSAGE, code='awaiting_approval') from None
            raise


class UserSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = ['id', 'username', 'email', 'first_name', 'last_name', 'role']
        read_only_fields = fields


SIGNUP_ROLES = [User.Role.PATIENT, User.Role.DOCTOR, User.Role.RECEPTIONIST, User.Role.PHARMACIST]


class RegisterSerializer(serializers.ModelSerializer):
    """Anyone may sign up as a patient and use the account at once.

    Doctors, front desk and pharmacy staff may ask for an account too, but it stays
    inactive until an admin approves it in Users & roles. Admin accounts are never
    offered here; only an existing admin creates one.
    """

    role = serializers.CharField(required=False, default=User.Role.PATIENT, write_only=True)
    awaiting_approval = serializers.BooleanField(read_only=True)

    class Meta:
        model = User
        fields = ['id', 'username', 'email', 'password', 'first_name', 'last_name', 'role', 'awaiting_approval']
        extra_kwargs = {
            'password': {'write_only': True},
            'email': {'required': True},
        }

    def validate_role(self, value):
        if value not in SIGNUP_ROLES:
            raise serializers.ValidationError(
                'Choose patient, doctor, receptionist or pharmacist. '
                'Admin accounts are only created by an administrator.')
        return value

    def validate_password(self, value):
        validate_password(value)
        return value

    @transaction.atomic
    def create(self, validated_data):
        role = validated_data.get('role', User.Role.PATIENT)
        is_staff_request = role != User.Role.PATIENT
        user = User.objects.create_user(
            username=validated_data['username'],
            email=validated_data.get('email', ''),
            password=validated_data['password'],
            first_name=validated_data.get('first_name', ''),
            last_name=validated_data.get('last_name', ''),
            role=role,
            is_active=not is_staff_request,
            awaiting_approval=is_staff_request,
        )
        if is_staff_request:
            admins = User.objects.filter(is_active=True).filter(
                models.Q(role=User.Role.ADMIN) | models.Q(is_superuser=True))
            name = user.get_full_name() or user.username
            Notification.objects.bulk_create([
                Notification(recipient=admin, message=(
                    f'{name} ({user.username}) signed up as {user.get_role_display().lower()} '
                    'and is waiting for approval in Admin > Users & roles.'))
                for admin in admins
            ])
        return user


def unique_username(first_name, last_name=''):
    base = slugify(f'{first_name} {last_name}')[:30] or 'patient'
    candidate = base
    while User.objects.filter(username=candidate).exists():
        candidate = f'{base}-{secrets.randbelow(9000) + 1000}'
    return candidate


class DepartmentSerializer(serializers.ModelSerializer):
    class Meta:
        model = Department
        fields = '__all__'

class DoctorSerializer(serializers.ModelSerializer):
    user_details = UserSerializer(source='user', read_only=True)

    class Meta:
        model = Doctor
        fields = [
            'id', 'user', 'user_details', 'department', 'specialization', 'phone',
            'experience', 'is_available', 'clinic_status', 'status_note',
            'consultation_fee', 'qualification', 'designation', 'average_consult_minutes',
        ]
        read_only_fields = ['average_consult_minutes']

    def validate_user(self, user):
        if self.instance is not None and user != self.instance.user:
            raise serializers.ValidationError('A doctor profile cannot be moved to another account.')
        if user.role != User.Role.DOCTOR:
            raise serializers.ValidationError('Pick an account that has the doctor role.')
        return user

class PatientSerializer(serializers.ModelSerializer):
    user_details = UserSerializer(source='user', read_only=True)
    age = serializers.IntegerField(read_only=True)

    # The front desk registering a walk-in creates the sign-in account from these.
    # A patient filling in their own profile reuses the account they signed up with.
    first_name = serializers.CharField(write_only=True, required=False, max_length=150)
    last_name = serializers.CharField(write_only=True, required=False, allow_blank=True, max_length=150)
    email = serializers.EmailField(write_only=True, required=False, allow_blank=True)

    ACCOUNT_FIELDS = ('first_name', 'last_name', 'email')

    class Meta:
        model = Patient
        fields = [
            'id', 'user', 'user_details', 'medical_record_number', 'date_of_birth', 'age',
            'gender', 'blood_group', 'address', 'phone',
            'emergency_contact_name', 'emergency_contact_phone',
            'allergies', 'chronic_conditions',
            'first_name', 'last_name', 'email',
        ]
        # Writable, this let a patient attach a profile to someone else's account.
        read_only_fields = ['medical_record_number', 'user']

    def _pop_account(self, validated_data):
        return {name: validated_data.pop(name) for name in self.ACCOUNT_FIELDS if name in validated_data}

    @transaction.atomic
    def create(self, validated_data):
        account = self._pop_account(validated_data)
        if 'user' not in validated_data:
            if not account.get('first_name'):
                raise serializers.ValidationError({'first_name': "Enter the patient's first name."})
            validated_data['user'] = User.objects.create_user(
                username=unique_username(account['first_name'], account.get('last_name', '')),
                password=None,
                role=User.Role.PATIENT,
                **account,
            )
        return super().create(validated_data)

    def update(self, instance, validated_data):
        account = self._pop_account(validated_data)
        if account:
            for name, value in account.items():
                setattr(instance.user, name, value)
            instance.user.save(update_fields=list(account))
        return super().update(instance, validated_data)

class AppointmentSerializer(serializers.ModelSerializer):
    patient_name = serializers.CharField(source='patient.__str__', read_only=True)
    # Shown to the doctor while prescribing for this visit.
    patient_allergies = serializers.CharField(source='patient.allergies', read_only=True)
    doctor_name = serializers.CharField(source='doctor.__str__', read_only=True)
    has_prescription = serializers.SerializerMethodField()

    # Status changes a booking accepts directly, keyed by the new status, listing the
    # statuses it may come from. Checked-in, in-consultation and completed carry
    # timestamps, so they only come from the check-in, start and complete actions.
    DESK_TRANSITIONS = {
        'pending': {'approved'},
        'approved': {'pending'},
        'cancelled': {'pending', 'approved', 'checked_in'},
    }
    PATIENT_EDITABLE = {'status', 'reason', 'cancelled_reason'}

    class Meta:
        model = Appointment
        fields = '__all__'
        read_only_fields = ['created_at', 'checked_in_at', 'started_at', 'completed_at']
        # validate() fills the patient in for a patient booking for themselves.
        extra_kwargs = {'patient': {'required': False}}
        # The model constraint drives DRF to add a unique-together validator whose
        # message is generic and lands on non_field_errors. validate() below reports
        # the clash against the date field instead, which is what the UI needs.
        validators = []

    def get_has_prescription(self, obj) -> bool:
        # The view selects the prescription alongside, so this costs no extra query.
        return hasattr(obj, 'prescription')

    def validate_appointment_date(self, when):
        if when < timezone.now():
            raise serializers.ValidationError('Appointments cannot be booked in the past.')
        return when

    def validate(self, attrs):
        user = self.context['request'].user
        role = role_of(user)

        if role == User.Role.PATIENT:
            self._limit_to_own_patient(attrs, user)
        elif role == User.Role.DOCTOR:
            self._limit_to_own_doctor(attrs, user)

        if self.instance is None and not attrs.get('patient'):
            raise serializers.ValidationError({'patient': 'This field is required.'})

        self._check_status(attrs)

        doctor = attrs.get('doctor') or getattr(self.instance, 'doctor', None)
        when = attrs.get('appointment_date') or getattr(self.instance, 'appointment_date', None)
        rebooking = self.instance is None or {'doctor', 'appointment_date'} & attrs.keys()

        # Only a new or moved booking needs a free, available doctor. Checking on every
        # edit meant nobody could cancel a visit with a doctor who had since gone away.
        if rebooking and doctor and not doctor.is_available:
            raise serializers.ValidationError({'doctor': 'This doctor is not accepting appointments.'})

        if rebooking and doctor and when:
            clash = Appointment.objects.filter(
                doctor=doctor, appointment_date=when
            ).exclude(status='cancelled')
            if self.instance:
                clash = clash.exclude(pk=self.instance.pk)
            if clash.exists():
                raise serializers.ValidationError(
                    {'appointment_date': 'That slot is already booked for this doctor.'}
                )

        return attrs

    def _limit_to_own_patient(self, attrs, user):
        own = getattr(user, 'patient', None)
        if own is None:
            raise serializers.ValidationError('Complete your patient profile before booking.')

        if self.instance is None:
            if attrs.get('patient', own) != own:
                raise serializers.ValidationError(
                    {'patient': 'You can only book appointments for yourself.'})
            attrs['patient'] = own
            # Approval and the meeting link stay with the clinic.
            attrs['status'] = 'pending'
            attrs.pop('meeting_link', None)
            return

        blocked = sorted(set(attrs) - self.PATIENT_EDITABLE)
        if blocked:
            raise serializers.ValidationError(
                {field: 'Patients can only cancel a booking or update its reason.' for field in blocked})
        if attrs.get('status', 'cancelled') != 'cancelled':
            raise serializers.ValidationError({'status': 'Patients can only cancel a booking.'})

    def _limit_to_own_doctor(self, attrs, user):
        own = getattr(user, 'doctor', None)
        doctor = attrs.get('doctor') or getattr(self.instance, 'doctor', None)
        if own is None or doctor != own:
            raise serializers.ValidationError({'doctor': 'You can only manage your own appointments.'})
        if self.instance is not None and attrs.get('patient', self.instance.patient) != self.instance.patient:
            raise serializers.ValidationError(
                {'patient': 'Cancel this booking and make a new one for another patient.'})

    def _check_status(self, attrs):
        new = attrs.get('status')
        if new is None:
            return

        if self.instance is None:
            if new not in ('pending', 'approved'):
                raise serializers.ValidationError({'status': 'A new booking starts as pending or approved.'})
            return

        current = self.instance.status
        if new == current:
            return
        allowed_from = self.DESK_TRANSITIONS.get(new)
        if allowed_from is None:
            raise serializers.ValidationError(
                {'status': 'Use check-in, start and complete to move a visit along.'})
        if current not in allowed_from:
            raise serializers.ValidationError(
                {'status': f'A {self.instance.get_status_display().lower()} appointment cannot be set to {new}.'})

class MedicineSerializer(serializers.ModelSerializer):
    class Meta:
        model = Medicine
        fields = '__all__'

    def validate_unit_price(self, price):
        if price < 0:
            raise serializers.ValidationError('The price cannot be negative.')
        return price


class MedicineStockSerializer(serializers.ModelSerializer):
    medicine_name = serializers.CharField(source='medicine.name', read_only=True)
    is_expired = serializers.BooleanField(read_only=True)
    needs_reorder = serializers.BooleanField(read_only=True)

    class Meta:
        model = MedicineStock
        fields = [
            'id', 'medicine', 'medicine_name', 'batch_number', 'quantity', 'reorder_level',
            'expiry_date', 'purchase_price', 'is_expired', 'needs_reorder',
        ]

    def validate_purchase_price(self, price):
        if price < 0:
            raise serializers.ValidationError('The price cannot be negative.')
        return price


class DoctorScheduleSerializer(serializers.ModelSerializer):
    doctor_name = serializers.CharField(source='doctor.__str__', read_only=True)
    weekday_display = serializers.CharField(source='get_weekday_display', read_only=True)

    class Meta:
        model = DoctorSchedule
        fields = ['id', 'doctor', 'doctor_name', 'weekday', 'weekday_display', 'start_time', 'end_time']
        # The overlap check in validate() covers the unique-together rule with a clearer message.
        validators = []

    def validate(self, attrs):
        def current(name):
            return attrs.get(name, getattr(self.instance, name, None))

        doctor, weekday = current('doctor'), current('weekday')
        start, end = current('start_time'), current('end_time')

        if start and end and end <= start:
            raise serializers.ValidationError({'end_time': 'The session must end after it starts.'})

        overlapping = DoctorSchedule.objects.filter(
            doctor=doctor, weekday=weekday, start_time__lt=end, end_time__gt=start)
        if self.instance:
            overlapping = overlapping.exclude(pk=self.instance.pk)
        if overlapping.exists():
            raise serializers.ValidationError(
                {'start_time': 'This overlaps another session for the same doctor that day.'})
        return attrs

class PrescriptionMedicineSerializer(serializers.ModelSerializer):
    # What the pharmacy can hand out now, so a short item is seen before dispensing.
    in_stock = serializers.SerializerMethodField()
    medicine_name = serializers.CharField(source='medicine.name', read_only=True)
    medicine_unit = serializers.CharField(source='medicine.unit', read_only=True)
    generic_name = serializers.CharField(source='medicine.generic_name', read_only=True)
    unit_price = serializers.DecimalField(source='medicine.unit_price', max_digits=10, decimal_places=2,
                                          read_only=True)

    class Meta:
        model = PrescriptionMedicine
        fields = ['medicine', 'medicine_name', 'medicine_unit', 'generic_name', 'unit_price',
                  'dosage', 'duration', 'frequency', 'instructions', 'quantity', 'in_stock']

    def get_in_stock(self, item) -> int:
        return usable_stock(item.medicine)

    def validate_quantity(self, quantity):
        if quantity < 1:
            raise serializers.ValidationError('Prescribe at least one.')
        return quantity


class LabTestSerializer(serializers.ModelSerializer):
    category_display = serializers.CharField(source='get_category_display', read_only=True)

    class Meta:
        model = LabTest
        fields = ['id', 'name', 'category', 'category_display', 'price', 'description', 'is_active']

    def validate_price(self, price):
        if price < 0:
            raise serializers.ValidationError('The price cannot be negative.')
        return price


class TestOrderBriefSerializer(serializers.ModelSerializer):
    """A test as it appears on a prescription."""

    test_name = serializers.CharField(source='test.name', read_only=True)
    price = serializers.DecimalField(source='test.price', max_digits=10, decimal_places=2, read_only=True)

    class Meta:
        model = TestOrder
        fields = ['id', 'test', 'test_name', 'price', 'instructions', 'status', 'result', 'result_flag',
                  'completed_at']
        read_only_fields = fields


class TestRequestSerializer(serializers.Serializer):
    test = serializers.PrimaryKeyRelatedField(queryset=LabTest.objects.filter(is_active=True))
    instructions = serializers.CharField(max_length=255, required=False, allow_blank=True)


class TestOrderSerializer(serializers.ModelSerializer):
    test_name = serializers.CharField(source='test.name', read_only=True)
    test_category = serializers.CharField(source='test.get_category_display', read_only=True)
    price = serializers.DecimalField(source='test.price', max_digits=10, decimal_places=2, read_only=True)
    patient = serializers.IntegerField(source='appointment.patient_id', read_only=True)
    patient_name = serializers.CharField(source='appointment.patient.__str__', read_only=True)
    patient_mrn = serializers.CharField(source='appointment.patient.medical_record_number', read_only=True)
    patient_age = serializers.IntegerField(source='appointment.patient.age', read_only=True, allow_null=True)
    patient_gender = serializers.CharField(source='appointment.patient.get_gender_display', read_only=True)
    doctor_name = serializers.CharField(source='appointment.doctor.__str__', read_only=True)
    visit_date = serializers.DateTimeField(source='appointment.appointment_date', read_only=True)
    completed_by_name = serializers.SerializerMethodField()

    RESULT_FIELDS = {'status', 'result', 'result_flag'}

    class Meta:
        model = TestOrder
        fields = [
            'id', 'appointment', 'test', 'test_name', 'test_category', 'price', 'patient', 'patient_name',
            'patient_mrn', 'patient_age', 'patient_gender', 'doctor_name', 'visit_date', 'instructions',
            'status', 'result', 'result_flag', 'completed_by_name', 'completed_at', 'ordered_at',
        ]
        read_only_fields = ['completed_at', 'ordered_at']

    def get_completed_by_name(self, order) -> str | None:
        user = order.completed_by
        return (user.get_full_name() or user.username) if user else None

    def validate(self, attrs):
        if self.instance is None:
            return self._validate_new(attrs)

        blocked = sorted(set(attrs) - self.RESULT_FIELDS)
        if blocked:
            raise serializers.ValidationError(
                {field: 'Only the status and result of an ordered test can change.' for field in blocked})
        if self.instance.status == TestOrder.Status.CANCELLED:
            raise serializers.ValidationError('This test was cancelled.')
        result = attrs.get('result', self.instance.result)
        if attrs.get('status') == TestOrder.Status.COMPLETED and not result.strip():
            raise serializers.ValidationError({'result': 'Enter the result before marking the test done.'})
        return attrs

    def _validate_new(self, attrs):
        appointment, test = attrs.get('appointment'), attrs.get('test')
        if appointment is None or test is None:
            raise serializers.ValidationError('Choose the visit and the test.')
        user = self.context['request'].user
        if role_of(user) == User.Role.DOCTOR and appointment.doctor.user_id != user.id:
            raise serializers.ValidationError({'appointment': 'You can only order tests for your own patients.'})
        if appointment.status == 'cancelled':
            raise serializers.ValidationError({'appointment': 'That visit was cancelled.'})
        if not test.is_active:
            raise serializers.ValidationError({'test': 'That test is no longer offered.'})
        attrs['status'] = TestOrder.Status.ORDERED
        attrs.pop('result', None)
        attrs.pop('result_flag', None)
        return attrs


class PrescriptionSerializer(serializers.ModelSerializer):
    medicines = PrescriptionMedicineSerializer(many=True, write_only=True, required=False)
    tests = TestRequestSerializer(many=True, write_only=True, required=False)
    prescription_medicines = PrescriptionMedicineSerializer(source='items', many=True, read_only=True)
    test_orders = TestOrderBriefSerializer(source='appointment.test_orders', many=True, read_only=True)
    patient_name = serializers.CharField(source='appointment.patient.__str__', read_only=True)
    doctor_name = serializers.CharField(source='appointment.doctor.__str__', read_only=True)
    appointment_date = serializers.DateTimeField(source='appointment.appointment_date', read_only=True)

    # For the printed prescription.
    patient_id = serializers.IntegerField(source='appointment.patient_id', read_only=True)
    patient_age = serializers.IntegerField(source='appointment.patient.age', read_only=True, allow_null=True)
    patient_gender = serializers.CharField(source='appointment.patient.get_gender_display', read_only=True)
    patient_mrn = serializers.CharField(source='appointment.patient.medical_record_number', read_only=True)
    patient_blood_group = serializers.CharField(source='appointment.patient.blood_group', read_only=True)
    patient_allergies = serializers.CharField(source='appointment.patient.allergies', read_only=True)
    doctor_specialization = serializers.CharField(source='appointment.doctor.specialization', read_only=True)
    doctor_qualification = serializers.CharField(source='appointment.doctor.qualification', read_only=True)
    doctor_designation = serializers.CharField(source='appointment.doctor.designation', read_only=True)
    doctor_license = serializers.CharField(source='appointment.doctor.license_number', read_only=True,
                                           allow_null=True)
    doctor_department = serializers.CharField(source='appointment.doctor.department.name', read_only=True,
                                              allow_null=True)
    bill_id = serializers.SerializerMethodField()

    class Meta:
        model = Prescription
        fields = [
            'id', 'appointment', 'patient_name', 'doctor_name', 'appointment_date',
            'diagnosis', 'notes', 'status', 'follow_up_date', 'created_at',
            'medicines', 'tests', 'prescription_medicines', 'test_orders',
            'patient_id', 'patient_age', 'patient_gender', 'patient_mrn', 'patient_blood_group',
            'patient_allergies', 'doctor_specialization', 'doctor_qualification', 'doctor_designation',
            'doctor_license',
            'doctor_department', 'bill_id',
        ]
        read_only_fields = ['created_at']

    def get_bill_id(self, prescription) -> int | None:
        bill = prescription.appointment.bills.order_by('created_at').first()
        return bill.id if bill else None

    def validate_appointment(self, appointment):
        user = self.context['request'].user
        if user.role == User.Role.DOCTOR and appointment.doctor.user_id != user.id:
            raise serializers.ValidationError(
                'You can only write prescriptions for your own appointments.'
            )
        return appointment

    def validate_status(self, status):
        if status == Prescription.Status.DISPENSED:
            raise serializers.ValidationError(
                'The pharmacy marks a prescription dispensed when it issues the stock.')
        return status

    def validate(self, attrs):
        if self.instance and self.instance.status == Prescription.Status.DISPENSED:
            raise serializers.ValidationError('A dispensed prescription can no longer be changed.')
        return attrs

    @transaction.atomic
    def create(self, validated_data):
        medicines_data = validated_data.pop('medicines', [])
        tests_data = validated_data.pop('tests', [])
        prescription = Prescription.objects.create(**validated_data)
        self._write_items(prescription, medicines_data)
        self._write_tests(prescription, tests_data)
        return prescription

    @transaction.atomic
    def update(self, instance, validated_data):
        medicines_data = validated_data.pop('medicines', None)
        tests_data = validated_data.pop('tests', None)
        for field, value in validated_data.items():
            setattr(instance, field, value)
        instance.save()

        if medicines_data is not None:
            instance.items.all().delete()
            self._write_items(instance, medicines_data)
        if tests_data is not None:
            # Tests with a result stay on record; only outstanding ones are replaced.
            instance.appointment.test_orders.filter(status=TestOrder.Status.ORDERED).delete()
            self._write_tests(instance, tests_data)
        return instance

    def _write_items(self, prescription, medicines_data):
        PrescriptionMedicine.objects.bulk_create([
            PrescriptionMedicine(prescription=prescription, **item)
            for item in medicines_data
        ])

    def _write_tests(self, prescription, tests_data):
        for item in tests_data:
            TestOrder.objects.create(
                appointment=prescription.appointment, test=item['test'],
                instructions=item.get('instructions', ''), ordered_by=prescription.prescribed_by)

class BillItemSerializer(serializers.ModelSerializer):
    line_total = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)

    class Meta:
        model = BillItem
        fields = ['id', 'description', 'service_type', 'quantity', 'unit_price', 'line_total', 'generated']
        read_only_fields = ['generated']

    def validate_quantity(self, quantity):
        if quantity < 1:
            raise serializers.ValidationError('The quantity must be at least 1.')
        return quantity

    def validate_unit_price(self, price):
        if price < 0:
            raise serializers.ValidationError('The price cannot be negative.')
        return price


class PaymentSerializer(serializers.ModelSerializer):
    class Meta:
        model = Payment
        fields = ['id', 'bill', 'amount', 'method', 'reference', 'received_at']
        read_only_fields = ['received_at']

    def validate_amount(self, amount):
        if amount <= 0:
            raise serializers.ValidationError('Enter an amount above zero.')
        return amount

    def validate(self, attrs):
        balance = attrs['bill'].balance
        if attrs['amount'] > balance:
            raise serializers.ValidationError(
                {'amount': f'That is more than the {balance} outstanding on this bill.'})
        return attrs


class BillSerializer(serializers.ModelSerializer):
    patient_name = serializers.CharField(source='patient.__str__', read_only=True)
    items = BillItemSerializer(many=True, read_only=True)
    line_items = BillItemSerializer(many=True, write_only=True, required=False)
    payments = PaymentSerializer(many=True, read_only=True)
    total = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    amount_paid = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    balance = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)

    # For the printed invoice.
    patient_mrn = serializers.CharField(source='patient.medical_record_number', read_only=True)
    patient_phone = serializers.CharField(source='patient.phone', read_only=True)
    patient_age = serializers.IntegerField(source='patient.age', read_only=True, allow_null=True)
    patient_gender = serializers.CharField(source='patient.get_gender_display', read_only=True)
    patient_address = serializers.CharField(source='patient.address', read_only=True)
    doctor_name = serializers.CharField(source='appointment.doctor.__str__', read_only=True, allow_null=True)
    visit_date = serializers.DateTimeField(source='appointment.appointment_date', read_only=True,
                                           allow_null=True)

    class Meta:
        model = Bill
        fields = [
            'id', 'patient', 'patient_name', 'appointment', 'invoice_number', 'amount', 'tax', 'discount',
            'paid', 'due_date', 'created_at', 'items', 'line_items', 'payments',
            'total', 'amount_paid', 'balance',
            'patient_mrn', 'patient_phone', 'patient_age', 'patient_gender', 'patient_address',
            'doctor_name', 'visit_date',
        ]
        # paid follows the payments recorded against the bill, so it is never set by hand.
        read_only_fields = ['created_at', 'invoice_number', 'paid']
        # With line items the amount is their sum, so it need not be sent.
        extra_kwargs = {'amount': {'required': False}}

    @transaction.atomic
    def create(self, validated_data):
        lines = validated_data.pop('line_items', [])
        if not lines and 'amount' not in validated_data:
            raise serializers.ValidationError({'amount': 'Enter an amount, or add the items being billed.'})
        bill = super().create(validated_data)
        BillItem.objects.bulk_create([BillItem(bill=bill, **line) for line in lines])
        return recompute_bill(bill)

    def update(self, instance, validated_data):
        validated_data.pop('line_items', None)
        if instance.items.exists():
            validated_data.pop('amount', None)  # the sum of the lines
        return recompute_bill(super().update(instance, validated_data))

    def validate(self, attrs):
        def current(name):
            return attrs.get(name, getattr(self.instance, name, Decimal('0')))

        if attrs.get('line_items'):
            attrs['amount'] = sum((line['unit_price'] * line['quantity'] for line in attrs['line_items']),
                                  Decimal('0'))
        amount, tax, discount = current('amount'), current('tax'), current('discount')
        for name, value in (('amount', amount), ('tax', tax), ('discount', discount)):
            if value < 0:
                raise serializers.ValidationError({name: 'This cannot be negative.'})
        if discount > amount + tax:
            raise serializers.ValidationError({'discount': 'The discount is larger than the bill.'})
        if self.instance is not None and amount + tax - discount < self.instance.amount_paid:
            raise serializers.ValidationError(
                {'discount': f'That would leave the bill below the {self.instance.amount_paid} already paid.'})
        return attrs

class NotificationSerializer(serializers.ModelSerializer):
    class Meta:
        model = Notification
        fields = ['id', 'message', 'is_read', 'created_at']
        read_only_fields = ['message', 'created_at']


SIGNATURES = {
    b'%PDF': 'application/pdf',
    b'\xff\xd8\xff': 'image/jpeg',
    b'\x89PNG\r\n\x1a\n': 'image/png',
}


def sniff_type(uploaded):
    uploaded.seek(0)
    head = uploaded.read(8)
    uploaded.seek(0)
    for signature, content_type in SIGNATURES.items():
        if head.startswith(signature):
            return content_type
    return None


class MedicalDocumentSerializer(serializers.ModelSerializer):
    patient_name = serializers.CharField(source='patient.__str__', read_only=True)
    file_url = serializers.FileField(source='file', read_only=True)

    class Meta:
        model = MedicalDocument
        fields = [
            'id', 'patient', 'patient_name', 'kind', 'title', 'file', 'file_url',
            'document_date', 'issued_by', 'notes', 'created_at',
        ]
        read_only_fields = ['created_at', 'patient']
        extra_kwargs = {'file': {'write_only': True}}

    def validate_file(self, uploaded):
        if uploaded.size > settings.MAX_UPLOAD_BYTES:
            limit = settings.MAX_UPLOAD_BYTES // (1024 * 1024)
            raise serializers.ValidationError(f'Files must be {limit} MB or smaller.')

        content_type = sniff_type(uploaded)
        if content_type not in settings.ALLOWED_UPLOAD_TYPES:
            raise serializers.ValidationError('Upload a PDF, JPG or PNG file.')

        suffix = Path(uploaded.name).suffix.lower()
        if suffix not in settings.ALLOWED_UPLOAD_TYPES[content_type]:
            raise serializers.ValidationError('The file extension does not match its contents.')

        return uploaded

    def validate_document_date(self, when):
        if when > timezone.localdate():
            raise serializers.ValidationError('A document cannot be dated in the future.')
        return when


class DocumentShareSerializer(serializers.ModelSerializer):
    document_title = serializers.CharField(source='document.title', read_only=True)
    shared_with_name = serializers.CharField(source='shared_with.get_full_name', read_only=True)
    is_active = serializers.BooleanField(read_only=True)

    class Meta:
        model = DocumentShare
        fields = [
            'id', 'document', 'document_title', 'shared_with', 'shared_with_name',
            'expires_at', 'revoked_at', 'is_active', 'created_at',
        ]
        read_only_fields = ['created_at', 'revoked_at']

    def validate_shared_with(self, user):
        if user.role != User.Role.DOCTOR:
            raise serializers.ValidationError('Records can only be shared with a doctor.')
        return user

    def validate_expires_at(self, when):
        if when <= timezone.now():
            raise serializers.ValidationError('The expiry must be in the future.')
        return when


class DocumentAccessLogSerializer(serializers.ModelSerializer):
    viewed_by_name = serializers.CharField(source='viewed_by.get_full_name', read_only=True)

    class Meta:
        model = DocumentAccessLog
        fields = ['id', 'document', 'viewed_by', 'viewed_by_name', 'viewed_at']


class DonorSerializer(serializers.ModelSerializer):
    name = serializers.CharField(source='user.get_full_name', read_only=True)
    can_donate = serializers.BooleanField(read_only=True)
    available_from = serializers.DateField(read_only=True)

    class Meta:
        model = Donor
        fields = [
            'id', 'blood_group', 'district', 'area', 'phone', 'is_available',
            'last_donation_date', 'can_donate', 'available_from', 'name', 'created_at',
        ]
        read_only_fields = ['created_at', 'last_donation_date']


class PublicDonorSerializer(serializers.ModelSerializer):
    """Deliberately omits phone and full name. Contact details are revealed only
    after a donor accepts a specific request."""

    first_name = serializers.CharField(source='user.first_name', read_only=True)

    class Meta:
        model = Donor
        fields = ['id', 'first_name', 'blood_group', 'district', 'area']


class BloodRequestSerializer(serializers.ModelSerializer):
    requested_by_name = serializers.CharField(source='requested_by.get_full_name', read_only=True)
    accepted_count = serializers.IntegerField(read_only=True)
    is_mine = serializers.SerializerMethodField()
    my_reply = serializers.SerializerMethodField()

    class Meta:
        model = BloodRequest
        fields = [
            'id', 'blood_group', 'units', 'hospital', 'district', 'needed_by',
            'urgency', 'note', 'status', 'created_at',
            'requested_by', 'requested_by_name', 'accepted_count', 'is_mine', 'my_reply',
        ]
        read_only_fields = ['created_at', 'requested_by', 'status']

    def get_is_mine(self, obj) -> bool:
        request = self.context.get('request')
        return bool(request and obj.requested_by_id == request.user.id)

    def get_my_reply(self, obj) -> str | None:
        request = self.context.get('request')
        donor = getattr(getattr(request, 'user', None), 'donor', None)
        if not donor:
            return None
        response = obj.responses.filter(donor=donor).first()
        return response.reply if response else None

    def validate_needed_by(self, when):
        if when < timezone.now():
            raise serializers.ValidationError('The needed-by time is already past.')
        return when

    def validate_units(self, units):
        if units > 10:
            raise serializers.ValidationError('Request 10 units or fewer.')
        return units


class DonorResponseSerializer(serializers.ModelSerializer):
    donor_name = serializers.CharField(source='donor.user.get_full_name', read_only=True)
    donor_phone = serializers.SerializerMethodField()
    blood_group = serializers.CharField(source='donor.blood_group', read_only=True)

    class Meta:
        model = DonorResponse
        fields = ['id', 'request', 'donor', 'donor_name', 'donor_phone',
                  'blood_group', 'reply', 'responded_at']
        read_only_fields = ['responded_at', 'donor']

    def get_donor_phone(self, obj) -> str | None:
        if obj.reply != DonorResponse.Reply.YES:
            return None
        request = self.context.get('request')
        viewer = getattr(request, 'user', None)
        if not viewer:
            return None
        if viewer == obj.request.requested_by or viewer == obj.donor.user:
            return obj.donor.phone
        return None


class DonationRecordSerializer(serializers.ModelSerializer):
    donor_name = serializers.CharField(source='donor.user.get_full_name', read_only=True)

    class Meta:
        model = DonationRecord
        fields = ['id', 'donor', 'donor_name', 'request', 'donated_on', 'hospital', 'units']


class MedicationDoseSerializer(serializers.ModelSerializer):
    medicine_name = serializers.CharField(source='schedule.medicine_name', read_only=True)
    dosage = serializers.CharField(source='schedule.dosage', read_only=True)
    instructions = serializers.CharField(source='schedule.instructions', read_only=True)

    class Meta:
        model = MedicationDose
        fields = ['id', 'schedule', 'medicine_name', 'dosage', 'instructions',
                  'due_at', 'state', 'confirmed_at']
        read_only_fields = ['confirmed_at', 'schedule']


# Every day of a schedule becomes one row per dose time, built in a single request.
# Without a cap, a ten-year schedule at six doses a day was 21,918 rows per POST.
MAX_SCHEDULE_DAYS = 366


class MedicationScheduleSerializer(serializers.ModelSerializer):
    adherence = serializers.IntegerField(read_only=True)
    dose_count = serializers.SerializerMethodField()

    class Meta:
        model = MedicationSchedule
        fields = ['id', 'medicine', 'medicine_name', 'dosage', 'instructions', 'times',
                  'start_date', 'end_date', 'is_active', 'prescription',
                  'adherence', 'dose_count', 'created_at']
        read_only_fields = ['created_at', 'prescription']

    def get_dose_count(self, obj) -> int:
        return obj.doses.count()

    def validate_times(self, times):
        if not times:
            raise serializers.ValidationError('Add at least one time of day.')
        if len(times) > 6:
            raise serializers.ValidationError('Six times a day is the maximum.')
        for clock in times:
            try:
                hour, minute = (int(part) for part in str(clock).split(':'))
            except ValueError:
                raise serializers.ValidationError('Use HH:MM for each time.') from None
            if not (0 <= hour < 24 and 0 <= minute < 60):
                raise serializers.ValidationError(f'{clock} is not a valid time.')
        return times

    def validate(self, attrs):
        times = attrs.get('times', getattr(self.instance, 'times', None))
        if not times:
            raise serializers.ValidationError({'times': 'Add at least one time of day.'})

        start = attrs.get('start_date') or getattr(self.instance, 'start_date', None)
        end = attrs.get('end_date') or getattr(self.instance, 'end_date', None)
        if start and end and end < start:
            raise serializers.ValidationError({'end_date': 'The end date is before the start date.'})
        if start and end and (end - start).days >= MAX_SCHEDULE_DAYS:
            raise serializers.ValidationError(
                {'end_date': f'A schedule can cover at most {MAX_SCHEDULE_DAYS} days.'})
        return attrs


class CareContactSerializer(serializers.ModelSerializer):
    class Meta:
        model = CareContact
        fields = ['id', 'name', 'phone', 'relationship', 'user',
                  'alert_after_misses', 'consent_given']
        # Linking the contact's own account sends them alerts about this patient.
        # Left writable, a patient could aim those alerts at any user, so an admin
        # links the account after confirming who the contact is.
        read_only_fields = ['user']


class AuditLogSerializer(serializers.ModelSerializer):
    actor_username = serializers.CharField(source='actor.username', read_only=True, allow_null=True)

    class Meta:
        model = AuditLog
        fields = [
            'id', 'created_at', 'actor', 'actor_username', 'actor_role', 'action',
            'target_model', 'target_id', 'changes', 'ip_address',
        ]
        read_only_fields = fields
