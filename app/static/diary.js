"use strict";

const $ = (id) => document.getElementById(id);
const errors = {400: "Проверьте введённые данные", 401: "Не удалось войти. Проверьте логин и пароль",
    403: "У вас нет прав на изменение", 404: "Запись не найдена",
    409: "Такая запись уже есть", 429: "Слишком много попыток. Подождите минуту",
    503: "Сервис проверки оценок недоступен. Попробуйте позже"};
let authorization = "";
let user = null;
let selected = null;
let offset = 0;
let query = "";
let listVersion = 0;
let detailVersion = 0;
const limit = 10;

async function api(path, method = "GET", body, credential = authorization) {
    const headers = {};
    if (credential) headers.Authorization = credential;
    if (body) headers["Content-Type"] = "application/json";
    const response = await fetch(path, {method, headers, body: body ? JSON.stringify(body) : undefined});
    if (response.status === 204) return;
    const data = await response.json();
    if (!response.ok) {
        const description = errors[response.status] || "Ошибка сервера";
        const error = new Error(response.status === 400 && data.error
            ? description + ": " + data.error : description);
        error.status = response.status;
        throw error;
    }
    return data;
}

function message(text = "") {
    $("message").textContent = text;
}

function form(id, action) {
    $(id).addEventListener("submit", async (event) => {
        event.preventDefault();
        message();
        const button = event.submitter;
        const buttons = event.target.querySelectorAll('button[type="submit"]');
        if ([...buttons].some((item) => item.disabled)) return;
        buttons.forEach((item) => { item.disabled = true; });
        try {
            await action(Object.fromEntries(new FormData(event.target)), button);
        } catch (error) {
            message(error.message);
        } finally {
            buttons.forEach((item) => { item.disabled = false; });
        }
    });
}

function showAccount() {
    $("login").hidden = Boolean(user);
    $("account").hidden = !user;
    $("create-panel").hidden = !user;
    $("profile").textContent = user ? "Вы вошли как " + user.username : "";
}

async function loadStudents() {
    const version = ++listVersion;
    const params = new URLSearchParams({limit, offset, q: query});
    const students = await api("/api/students?" + params);
    if (version !== listVersion) return;
    if (!students.length && offset > 0) {
        offset -= limit;
        return loadStudents();
    }
    $("students").replaceChildren();
    for (const student of students) {
        const li = document.createElement("li");
        const button = document.createElement("button");
        button.type = "button";
        button.textContent = student.full_name + " · " + student.school_class;
        button.setAttribute("aria-current", String(student.id === selected));
        button.onclick = () => openStudent(student.id);
        li.append(button);
        $("students").append(li);
    }
    if (!students.length) $("students").textContent = "Ученики не найдены.";
    $("previous").disabled = offset === 0;
    $("next").disabled = students.length < limit;
    $("page").textContent = "Страница " + (offset / limit + 1);
}

async function openStudent(id, keepForm = false) {
    const version = ++detailVersion;
    selected = id;
    if (!keepForm) {
        $("hint").hidden = false;
        $("details").hidden = true;
        message();
        loadStudents().catch((error) => message(error.message));
    }
    const path = "/api/students/" + id;
    try {
        const [student, grades] = await Promise.all([api(path), api(path + "/grades")]);
        if (version !== detailVersion) return;
        $("hint").hidden = true;
        $("details").hidden = false;
        $("student-name").textContent = student.full_name + " · " + student.school_class;
        const canEdit = user && (user.role === "admin" || user.id === student.owner_id);
        $("edit").hidden = $("grade").hidden = !canEdit;
        if (!keepForm) {
            $("edit").elements.full_name.value = student.full_name;
            $("edit").elements.school_class.value = student.school_class;
            $("grade").reset();
        }
        $("grades").replaceChildren();
        for (const grade of grades) {
            const li = document.createElement("li");
            li.textContent = grade.subject + " · " + grade.score + " · " + grade.date;
            $("grades").append(li);
        }
        if (!grades.length) $("grades").textContent = "Оценок пока нет.";
    } catch (error) {
        if (version !== detailVersion) return;
        $("details").hidden = true;
        $("hint").hidden = false;
        selected = null;
        message(error.message);
    }
}

form("login", async ({username, password}, button) => {
    username = username.trim();
    if (!/^[a-zA-Z0-9_.-]{1,64}$/.test(username) || !/^[\x20-\x7e]+$/.test(password)) {
        throw new Error("Для Basic Auth используйте логин и пароль из латинских символов, цифр или знаков");
    }
    if (button?.value === "register") {
        try {
            await api("/auth/register", "POST", {username, password}, "");
        } catch (error) {
            if (error.status === 409) throw new Error("Этот логин уже занят. Войдите или выберите другой логин.");
            throw error;
        }
        $("login").elements.password.value = "";
        $("login").elements.password.focus();
        message("Аккаунт создан. Введите пароль и нажмите «Войти».");
        return;
    }
    const credential = "Basic " + btoa(username + ":" + password);
    user = await api("/auth/me", "GET", undefined, credential);
    authorization = credential;
    $("login").reset();
    showAccount();
    if (selected !== null) await openStudent(selected);
});

$("logout").onclick = () => {
    authorization = "";
    user = null;
    showAccount();
    if (selected !== null) openStudent(selected);
    message();
};

form("search", async ({q}) => {
    query = q;
    offset = 0;
    await loadStudents();
});
$("previous").onclick = () => {
    offset = Math.max(0, offset - limit);
    loadStudents().catch((error) => message(error.message));
};
$("next").onclick = () => {
    offset += limit;
    loadStudents().catch((error) => message(error.message));
};

form("create", async (data) => {
    const student = await api("/api/students", "POST", data);
    $("create").reset();
    await openStudent(student.id);
});
form("edit", async (data) => {
    const id = selected;
    await api("/api/students/" + id, "PATCH", data);
    if (selected === id) await openStudent(id);
});
$("delete").onclick = async () => {
    const id = selected;
    if (!window.confirm("Удалить ученика и все его оценки?")) return;
    try {
        await api("/api/students/" + id, "DELETE");
        if (selected === id) {
            ++detailVersion;
            selected = null;
            $("details").hidden = true;
            $("hint").hidden = false;
        }
        message("Ученик удалён.");
        await loadStudents();
    } catch (error) {
        message(error.message);
    }
};
form("grade", async (data) => {
    const id = selected;
    data.score = Number(data.score);
    await api("/api/students/" + id + "/grades", "POST", data);
    if (selected === id) {
        $("grade").reset();
        await openStudent(id, true);
    }
});

const events = new EventSource("/api/events");
events.onopen = () => {
    $("live").textContent = "Обновляется автоматически";
    loadStudents().catch((error) => message(error.message));
    if (selected !== null) openStudent(selected, true);
};
events.onerror = () => { $("live").textContent = "Восстанавливаем связь…"; };
events.onmessage = () => {
    loadStudents().catch((error) => message(error.message));
    if (selected !== null) openStudent(selected, true);
};
loadStudents().catch((error) => message(error.message));
