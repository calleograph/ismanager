"""Leaks and false positives found by fuzzing with invented data."""
import pytest

from app.privacy import names
from app.privacy.processing import analyze

pytestmark = pytest.mark.skipif(not (names.NLP_DIR / names.NER_FILE).is_file(), reason="requires local NLP models")

HIDDEN = [
    ("| Логин | Пароль |\n| ops-robot87 | yKsfA2#p69idr+F |", "yKsfA2"),
    ("Name | Password\nrobot | 8NUqH1k2YseFHn", "8NUqH1k2"),
    ("sshpass -p '0sReozz4&%2*' ssh a@192.0.2.44", "0sReozz4"),
    ("mysql -u ivan -pgravel-cedar-2563 shop", "gravel-cedar"),
    ("docker login -u svc -p Cf$mvUcLu1es registry.example.invalid", "mvUcLu1es"),
    ("net use Z: \\\\fs01.example.invalid\\share 6uA&cL4xKcOj& /user:anna_k92", "6uA&cL4"),
    ("PIN-код 3507", "3507"),
    ("sms code 184990", "184990"),
    ("сбросили пароль, новый GD8eAdZ7e50.", "GD8eAdZ7"),
    ("tester_qa60:p5ylP%AXS71", "p5ylP"),
    ("Автомобиль Е600ОА116.", "Е600ОА"),
    ("Почта: ivan.petrov@домен.рф.", "petrov"),
    ("Почта: ivan.petrov at yandex dot ru.", "petrov"),
    ("Уважаемый Иван Петрович Сидоров, позвоните.", "Сидоров"),
    ("Заявитель Елена Сергеевна Смирнова, см. ниже.", "Смирнова"),
    ("Заявитель А.Г. Саакян, проживает по адресу.", "Саакян"),
    ("Карта: 4276\u00a09975\u00a02882\u00a00018.", "0018"),
    ("Счёт 40817 810 109281590139.", "109281590139"),
    ("р. 12.03.85.", "12.03.85"),
    ("Почта: ol-ga at yandex.ru.", "ol-ga"),
    ("Почта: anna88@ почта.рф.", "anna88"),
    ("ФИО: кузнецова ольга", "кузнецова"),
    ("Тел. 9001234567.", "9001234567"),
    ("Телефон: 900-123-45-67.", "123-45-67"),
]
UNTOUCHED = [
    "def get_password_hash(password: str) -> str:",
    "Пароль: не менять",
    "Заявитель обратился повторно.",
    "password: ${DB_PASSWORD}",
    "Пароль: ____________",
    "api_key = os.environ['API_KEY']",
    "secret = settings.SECRET_KEY",
    "const token = await getToken();",
    "Адрес сервера в сети не указан, порт 443 закрыт, см. журнал.",
]


@pytest.mark.parametrize("source,secret", HIDDEN)
def test_value_is_hidden(source, secret):
    assert secret not in analyze(source).text


@pytest.mark.parametrize("source", UNTOUCHED)
def test_harmless_text_is_kept(source):
    assert analyze(source).text == source
