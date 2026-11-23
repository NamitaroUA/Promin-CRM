from django.db import migrations

# (audience, question, answer); order is the position within the audience
FAQ = [
    ("all", 'Що таке «Промінь»?', 'Система IT-гуртка коледжу: пости про заходи, заявки на участь і репутація (PR) за активність.'),
    ("all", 'Як отримати обліковий запис?', 'Облікові записи створює адміністратор. Якщо у вас його немає, зверніться до викладача гуртка.'),
    ("all", 'Як змінити фото профілю?', 'Профіль → «Редагувати профіль» → поле «Фото профілю». Фото обрізається до квадрата і стискається автоматично.'),
    ("student", 'Як подати заявку на участь?', 'Відкрийте пост заходу, опишіть свою роль і за бажанням додайте сертифікат (JPG, PNG або PDF). Подати заявку можна будь-коли.'),
    ("student", 'Скільки PR я отримаю?', 'Кількість обирає викладач під час підтвердження: 0, 5, 10, 15 або 20 PR. Правила — у таблиці на цій сторінці.'),
    ("student", 'Чому мою заявку відхилили?', 'Причину видно на сторінці заявки. Виправте заявку й подайте її повторно.'),
    ("student", 'Хто бачить мої досягнення?', 'Підтверджені досягнення бачать усі в вашому профілі. Заявки на розгляді й відхилені бачите лише ви та викладач, під чиїм постом ви їх подали.'),
    ("teacher", 'Як підтвердити участь і нарахувати PR?', 'Досягнення → «На розгляді» → «Підтвердити…». Оберіть кількість PR (навіть 0 потрібно обрати явно) і за потреби додайте коментар.'),
    ("teacher", 'Чи можна змінити PR пізніше?', 'Так, кнопка «Змінити» біля підтвердженої заявки. Кожна зміна записується в історію.'),
    ("teacher", 'Як відхилити вже підтверджену заявку?', "На сторінці заявки натисніть «Відхилити» і вкажіть причину — вона обов'язкова. PR студента знімається."),
    ("teacher", 'Чому я не бачу заявки під чужими постами?', 'Викладач бачить лише заявки під власними постами. Заявки під усіма постами бачить Root Editor.'),
    ("teacher", 'Як додати дати, обкладинку і фото до посту?', "Під час створення або редагування посту: дата початку обов'язкова, кінець, обкладинка і до 10 фото — за бажанням."),
]


def create_faq(apps, schema_editor):
    FAQItem = apps.get_model("users", "FAQItem")
    positions = {}
    rows = []
    for audience, question, answer in FAQ:
        positions[audience] = positions.get(audience, 0) + 1
        rows.append(FAQItem(
            audience=audience, question=question, answer=answer, order=positions[audience],
        ))
    FAQItem.objects.bulk_create(rows)


def delete_faq(apps, schema_editor):
    FAQItem = apps.get_model("users", "FAQItem")
    for audience, question, _ in FAQ:
        FAQItem.objects.filter(audience=audience, question=question).delete()


class Migration(migrations.Migration):
    dependencies = [("users", "0006_set_approved_at")]

    operations = [migrations.RunPython(create_faq, delete_faq)]
