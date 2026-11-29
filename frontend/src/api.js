import axios from "axios";

// VITE_API_URL is the API's /api/v1/ address. Given only the server's address (an easy
// slip when setting it on a host), every call would hit a 404, so the path is added here.
function apiBase(value) {
  const base = (value || "http://127.0.0.1:8000/api/v1/").trim().replace(/\/+$/, "");
  return /\/api\/v\d+$/.test(base) ? `${base}/` : `${base}/api/v1/`;
}

const API = axios.create({
  baseURL: apiBase(import.meta.env.VITE_API_URL),
});


API.interceptors.request.use((config) => {
  const token = localStorage.getItem("access_token");
  if (token) {
    config.headers.Authorization = `Bearer ${token}`;
  }
  return config;
});

// Access tokens last 15 minutes. On a 401 we refresh once and replay the request.
// All requests that fail while a refresh is in flight wait on the same promise,
// otherwise a page with several parallel calls fires a burst of refreshes.
let refreshing = null;

function clearSession() {
  localStorage.removeItem("access_token");
  localStorage.removeItem("refresh_token");
}

API.interceptors.response.use(
  (response) => response,
  async (error) => {
    const original = error.config;
    const isAuthCall =
      original?.url?.includes("login/") || original?.url?.includes("token/refresh/");

    if (error.response?.status !== 401 || original?._retried || isAuthCall) {
      return Promise.reject(error);
    }

    const refreshToken = localStorage.getItem("refresh_token");
    if (!refreshToken) {
      clearSession();
      return Promise.reject(error);
    }

    original._retried = true;

    refreshing =
      refreshing ??
      API.post("token/refresh/", { refresh: refreshToken })
        .then(({ data }) => {
          localStorage.setItem("access_token", data.access);
          if (data.refresh) localStorage.setItem("refresh_token", data.refresh);
          return data.access;
        })
        .finally(() => {
          refreshing = null;
        });

    try {
      const token = await refreshing;
      original.headers.Authorization = `Bearer ${token}`;
      return API(original);
    } catch (refreshError) {
      clearSession();
      window.location.assign("/login");
      return Promise.reject(refreshError);
    }
  },
);


export async function login(username, password) {
  const response = await API.post("login/", { username, password });
  return response.data;
}

export async function register(userData) {
  const response = await API.post("register/", userData);
  return response.data;
}

export async function fetchDashboard() {
  const response = await API.get("dashboard/");
  return response.data;
}

export async function fetchMe() {
  const response = await API.get("auth/me/");
  return response.data;
}

// Signs every other session out; the fresh pair returned keeps this browser signed in.
export async function changePassword(currentPassword, newPassword) {
  const response = await API.post("auth/password/", {
    current_password: currentPassword,
    new_password: newPassword,
  });
  localStorage.setItem("access_token", response.data.access);
  localStorage.setItem("refresh_token", response.data.refresh);
  return response.data;
}

export async function requestPasswordReset(email) {
  const response = await API.post("auth/password-reset/", { email });
  return response.data;
}

export async function confirmPasswordReset(uid, token, newPassword) {
  const response = await API.post("auth/password-reset/confirm/", { uid, token, new_password: newPassword });
  return response.data;
}

export async function logout() {
  const refresh = localStorage.getItem("refresh_token");
  if (refresh) {
    try {
      await API.post("logout/", { refresh });
    } catch {
      // token already expired or blacklisted; clearing locally is enough
    }
  }
  clearSession();
}


function createCrudApi(resourcePath) {
  return {
    // The API is paginated, so a list response is {count, next, previous, results}.
    // Callers want the rows, so unwrap here rather than at every call site.
    list: async (params) => {
      const response = await API.get(`${resourcePath}/`, { params });
      return response.data?.results ?? response.data;
    },

    // For paging or showing a total, when the envelope itself is needed.
    listPage: async (params) => {
      const response = await API.get(`${resourcePath}/`, { params });
      return response.data;
    },

    // Every page, for pickers that must offer the whole set rather than the first 25.
    listAll: async (params) => {
      const rows = [];
      for (let page = 1; ; page += 1) {
        const response = await API.get(`${resourcePath}/`, { params: { ...params, page } });
        if (!response.data?.results) return response.data;
        rows.push(...response.data.results);
        if (!response.data.next) return rows;
      }
    },
    get: async (id) => {
      const response = await API.get(`${resourcePath}/${id}/`);
      return response.data;
    },
    create: async (data) => {
      const response = await API.post(`${resourcePath}/`, data);
      return response.data;
    },
    update: async (id, data) => {
      const response = await API.put(`${resourcePath}/${id}/`, data);
      return response.data;
    },
    patch: async (id, data) => {
      const response = await API.patch(`${resourcePath}/${id}/`, data);
      return response.data;
    },
    remove: async (id) => {
      const response = await API.delete(`${resourcePath}/${id}/`);
      return response.data;
    },
  };
}

export async function fetchAvailableSlots(doctorId, day) {
  const response = await API.get(`doctors/${doctorId}/available-slots/`, {
    params: { date: day },
  });
  return response.data;
}

export async function dispensePrescription(id) {
  const response = await API.post(`prescriptions/${id}/dispense/`);
  return response.data;
}

export async function payBill(id, payment) {
  const response = await API.post(`bills/${id}/pay/`, payment);
  return response.data;
}

// The invoice endpoint needs the auth header, so a plain link in a new tab gets
// a 401. Fetch it through the client and hand the browser a blob instead.
// A tab opened after an await no longer counts as the user's click and is blocked
// as a popup, so the tab opens first, during the click, and is pointed at the
// invoice once it arrives. Call this straight from the click handler.
export async function openInvoice(id) {
  const tab = window.open("", "_blank");
  if (tab) tab.opener = null;

  let response;
  try {
    response = await API.get(`bills/${id}/invoice/`, { responseType: "blob" });
  } catch (problem) {
    tab?.close();
    throw problem;
  }

  const url = URL.createObjectURL(response.data);
  if (tab) {
    tab.location.href = url;
  } else {
    // Popups blocked outright: save the invoice instead of losing it.
    const link = document.createElement("a");
    link.href = url;
    link.download = `invoice-${id}.html`;
    link.click();
  }
  setTimeout(() => URL.revokeObjectURL(url), 60_000);
}

export async function fetchNotifications() {
  const response = await API.get("notifications/");
  return response.data?.results ?? response.data;
}

export async function markNotificationsRead() {
  const response = await API.post("notifications/mark-all-read/");
  return response.data;
}

export async function fetchMyQueue() {
  const response = await API.get("queue/me/");
  return response.data;
}

// A patient's past visits, diagnoses, medicines and results. Admins and treating doctors.
export async function fetchPatientHistory(patientId) {
  const response = await API.get(`patients/${patientId}/history/`);
  return response.data;
}

export async function fetchDoctorQueue(doctorId) {
  const response = await API.get(`queue/doctor/${doctorId}/`);
  return response.data;
}

export async function checkInAppointment(id) {
  const response = await API.post(`appointments/${id}/check-in/`);
  return response.data;
}

export async function startAppointment(id) {
  const response = await API.post(`appointments/${id}/start/`);
  return response.data;
}

export async function completeAppointment(id) {
  const response = await API.post(`appointments/${id}/complete/`);
  return response.data;
}

export async function setClinicStatus(doctorId, clinicStatus, statusNote = "") {
  const response = await API.patch(`doctors/${doctorId}/availability/`, {
    clinic_status: clinicStatus,
    status_note: statusNote,
  });
  return response.data;
}

export async function uploadDocument(form) {
  const response = await API.post("documents/", form, {
    headers: { "Content-Type": "multipart/form-data" },
  });
  return response.data;
}

export async function downloadDocument(id, title) {
  const response = await API.get(`documents/${id}/download/`, { responseType: "blob" });
  const url = URL.createObjectURL(response.data);
  const link = document.createElement("a");
  link.href = url;
  // The title has no extension; take it from the stored file so the download opens.
  const stored = response.headers["content-disposition"]?.match(/filename="?([^";]+)"?/)?.[1];
  const extension = stored?.includes(".") ? stored.slice(stored.lastIndexOf(".")) : "";
  link.download = extension && !title.toLowerCase().endsWith(extension.toLowerCase()) ? `${title}${extension}` : title;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 60_000);
}

export async function shareDocument(id, doctorUserId, expiresAt) {
  const response = await API.post(`documents/${id}/share/`, {
    shared_with: doctorUserId,
    expires_at: expiresAt,
  });
  return response.data;
}

export async function fetchDocumentAccessLog(id) {
  const response = await API.get(`documents/${id}/access-log/`);
  return response.data;
}

export async function fetchSharedWithMe() {
  const response = await API.get("document-shares/shared-with-me/");
  return response.data;
}

export const documentsApi = createCrudApi("documents");
export const documentSharesApi = createCrudApi("document-shares");
export async function fetchMyDonorProfile() {
  const response = await API.get("donors/me/");
  return response.data;
}

export async function respondToRequest(id, reply) {
  const response = await API.post(`blood-requests/${id}/respond/`, { reply });
  return response.data;
}

export async function fetchResponders(id) {
  const response = await API.get(`blood-requests/${id}/responders/`);
  return response.data;
}

export async function closeBloodRequest(id, status = "fulfilled") {
  const response = await API.post(`blood-requests/${id}/close/`, { status });
  return response.data;
}

export const donorsApi = createCrudApi("donors");
export const bloodRequestsApi = createCrudApi("blood-requests");
export async function fetchTodayDoses() {
  const response = await API.get("doses/today/");
  return response.data;
}

export async function markDose(id, state) {
  const response = await API.post(`doses/${id}/${state}/`);
  return response.data;
}

export async function remindersFromPrescription(prescriptionId, timesPerDay) {
  const response = await API.post("medication-schedules/from-prescription/", {
    prescription: prescriptionId,
    times_per_day: timesPerDay,
  });
  return response.data;
}

export const medicationSchedulesApi = createCrudApi("medication-schedules");
export const careContactsApi = createCrudApi("care-contacts");
export const departmentsApi = createCrudApi("departments");
export const doctorsApi = createCrudApi("doctors");
export const patientsApi = createCrudApi("patients");
export const appointmentsApi = createCrudApi("appointments");
export const prescriptionsApi = createCrudApi("prescriptions");
export const medicinesApi = createCrudApi("medicines");
export const billsApi = createCrudApi("bills");
export const medicineStockApi = createCrudApi("medicine-stock");
export const labTestsApi = createCrudApi("lab-tests");
export const testOrdersApi = createCrudApi("test-orders");

export async function addBillItem(billId, item) {
  const response = await API.post(`bills/${billId}/add-item/`, item);
  return response.data;
}

export async function removeBillItem(billId, itemId) {
  const response = await API.post(`bills/${billId}/remove-item/${itemId}/`);
  return response.data;
}

// Name and contact details for printed letterheads. Public, and fetched once.
// Admins edit them in Admin -> Hospital details, which drops this copy.
let clinicDetails = null;
export async function fetchClinic() {
  if (!clinicDetails) clinicDetails = API.get("clinic/").then((response) => response.data);
  try {
    return await clinicDetails;
  } catch (problem) {
    clinicDetails = null;
    throw problem;
  }
}

// Printable pages open in their own tab. Opening synchronously inside the click keeps
// popup blockers quiet; ?auto=1 brings up the print dialog once the page has loaded.
export function openPrintable(path) {
  window.open(`${path}?auto=1`, "_blank");
}

// Saves a server-made PDF (prescription, invoice, lab report) under the name the API
// gives it. Fetched through the client because the request needs the sign-in token.
export async function downloadPdf(path, fallbackName) {
  const response = await API.get(path, { responseType: "blob" });
  const disposition = response.headers["content-disposition"] ?? "";
  const name = disposition.match(/filename="?([^";]+)"?/)?.[1] ?? fallbackName;
  const url = URL.createObjectURL(new Blob([response.data], { type: "application/pdf" }));
  const link = document.createElement("a");
  link.href = url;
  link.download = name;
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 60_000);
}
export const doctorSchedulesApi = createCrudApi("doctor-schedules");

// Admin section. Every endpoint below answers 403 for any role but admin.
export const adminUsersApi = createCrudApi("admin/users");
export const auditLogsApi = createCrudApi("admin/audit-logs");

// The Django admin, for the rare record the React screens do not cover.
export const DJANGO_ADMIN_URL =
  import.meta.env.VITE_DJANGO_ADMIN_URL ?? new URL("/admin/", API.defaults.baseURL).href;

export async function fetchHospitalDetails() {
  const response = await API.get("admin/hospital/");
  return response.data;
}

export async function saveHospitalDetails(details) {
  const response = await API.put("admin/hospital/", details);
  clinicDetails = null;
  return response.data;
}

export async function fetchAdminReport(params) {
  const response = await API.get("admin/reports/", { params });
  return response.data;
}

export async function fetchAdminOverview() {
  const response = await API.get("admin/overview/");
  return response.data;
}

export async function setUserPassword(id, password) {
  const response = await API.post(`admin/users/${id}/set-password/`, { password });
  return response.data;
}

export async function unlockUser(id) {
  const response = await API.post(`admin/users/${id}/unlock/`);
  return response.data;
}

// Staff who signed themselves up wait inactive until an admin approves or rejects them.
export async function approveUser(id) {
  const response = await API.post(`admin/users/${id}/approve/`);
  return response.data;
}

export async function rejectUser(id) {
  const response = await API.post(`admin/users/${id}/reject/`);
  return response.data;
}

export async function fetchAuditModels() {
  const response = await API.get("admin/audit-logs/models/");
  return response.data;
}