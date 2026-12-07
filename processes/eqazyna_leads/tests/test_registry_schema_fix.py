from eqazyna_bitrix.scraper import parse_applications

def test_registry_five_columns_preserves_application_without_bin():
    html = '''<table><thead><tr><th>Дата создания</th><th>Номер документа</th>
    <th>Наименование заявителя</th><th>Тип документа</th><th>Статус заявки</th></tr></thead>
    <tbody><tr><td>07.12.2026 10:00:00</td><td>100-NEA</td><td>ТОО «Пример»</td>
    <td>Заявка на разведку ТПИ</td><td>Принято</td></tr></tbody></table>'''
    row, = parse_applications(html, 'https://example.test')
    assert row.doc_number == '100-NEA'
    assert row.applicant_name == 'ТОО «Пример»'
    assert row.bin == ''
    assert row.status == 'Принято'


def test_registry_six_columns_still_reads_bin():
    row, = parse_applications('<table><tr><td>07.12.2026 10:00:00</td><td>100-NEA</td><td>260140012851</td><td>ТОО Пример</td><td>Заявка на разведку ТПИ</td><td>Принято</td></tr></table>' , 'https://example.test')
    assert row.bin == '260140012851'


def test_text_fallback_without_bin():
    row, = parse_applications('07.12.2026 10:00:00 100-NEA ТОО «Пример» Заявка на разведку ТПИ Принято', 'https://example.test')
    assert row.bin == ''
    assert row.applicant_name == 'ТОО «Пример»'
