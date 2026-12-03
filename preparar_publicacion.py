#!/usr/bin/env python3
"""Construye la publicación a partir de los CSV del motor PFC Glicko-2 en R."""
import argparse
import csv
import json
import math
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo


def leer_csv(archivo):
    with archivo.open('r', encoding='utf-8-sig', newline='') as f:
        return list(csv.DictReader(f))


def numero(valor):
    if valor is None or str(valor).strip() in ('', 'NA', 'NaN'):
        return None
    resultado = float(valor)
    if not math.isfinite(resultado):
        raise ValueError('Se encontró un número no finito en la salida del motor.')
    return resultado


def entero(valor):
    n = numero(valor)
    if n is None or not n.is_integer() or n < 0:
        raise ValueError('Se encontró un contador no válido en la salida del motor.')
    return int(n)


def booleano(valor):
    texto = str(valor).strip().upper()
    if texto in ('TRUE', 'T', '1'):
        return True
    if texto in ('FALSE', 'F', '0'):
        return False
    raise ValueError('El campo calificable no contiene un valor válido.')


def es_desert(valor):
    return str(valor or '').strip().upper() == 'DESERT'


from collections import defaultdict as _defaultdict
from datetime import datetime as _datetime, timedelta as _timedelta
from pathlib import PurePosixPath as _PurePosixPath
from xml.etree import ElementTree as _ET
import re as _re
import zipfile as _zipfile

_XL = '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'
_REL = '{http://schemas.openxmlformats.org/officeDocument/2006/relationships}'
_PKG_REL = '{http://schemas.openxmlformats.org/package/2006/relationships}'


def _clean_cell(value):
    return '' if value is None else str(value).strip()


def _sheet_rows(zf, path, strings):
    """Lee valores y resultados de fórmulas guardados en un XLSX, sin dependencias externas."""
    with zf.open(path) as xml_file:
        for _, row in _ET.iterparse(xml_file, events=('end',)):
            if row.tag != _XL + 'row':
                continue
            cells = {}
            for cell in row.findall(_XL + 'c'):
                reference = cell.get('r', '')
                match = _re.match(r'^([A-Z]+)', reference)
                if not match:
                    continue
                column = 0
                for char in match.group(1):
                    column = column * 26 + ord(char) - ord('A') + 1
                typ = cell.get('t', 'n')
                value = cell.findtext(_XL + 'v')
                if typ == 's':
                    try:
                        value = strings[int(value)]
                    except (ValueError, IndexError, TypeError):
                        value = None
                elif typ == 'inlineStr':
                    value = ''.join(t.text or '' for t in cell.iter(_XL + 't'))
                elif typ == 'e':
                    value = None
                cells[column] = value
            if cells:
                yield int(row.get('r', '0')), cells
            row.clear()


def _read_workbook_tables(path):
    """Obtiene event y results con cabeceras y números de fila originales."""
    with _zipfile.ZipFile(path) as zf:
        wb = _ET.fromstring(zf.read('xl/workbook.xml'))
        rels = _ET.fromstring(zf.read('xl/_rels/workbook.xml.rels'))
        targets = {r.get('Id'): r.get('Target') for r in rels.findall(_PKG_REL + 'Relationship')}
        lookup = {s.get('name'): targets.get(s.get(_REL + 'id')) for s in wb.findall('.//' + _XL + 'sheet')}
        if any(not lookup.get(name) for name in ('event','results')):
            raise ValueError('Falta la hoja event o results en la copia descargada.')
        strings = []
        if 'xl/sharedStrings.xml' in zf.namelist():
            with zf.open('xl/sharedStrings.xml') as shared:
                for _, si in _ET.iterparse(shared, events=('end',)):
                    if si.tag == _XL + 'si':
                        strings.append(''.join(t.text or '' for t in si.iter(_XL + 't')))
                        si.clear()
        props = wb.find(_XL + 'workbookPr')
        date1904 = props is not None and props.get('date1904', '').lower() in ('1', 'true')
        tables = {}
        headers = {}
        for name in ('event','results'):
            target = lookup[name]
            path_in_zip = target.lstrip('/') if target.startswith('/') else str(_PurePosixPath('xl') / target)
            iterator = iter(_sheet_rows(zf, path_in_zip, strings))
            try:
                _, first = next(iterator)
            except StopIteration:
                raise ValueError('La hoja ' + name + ' está vacía.')
            columns = {column: _clean_cell(value) for column, value in first.items() if _clean_cell(value)}
            headers[name] = set(columns.values())
            tables[name] = [{'_fila_hoja':rownum, **{columns[c]: v for c, v in row.items() if c in columns}} for rownum,row in iterator]
        return tables, date1904, headers


def _excel_date(value, date1904=False):
    raw = _clean_cell(value)
    if not raw:
        return None
    try:
        return (_datetime(1904,1,1) + _timedelta(days=float(raw))).date().isoformat() if date1904 else (_datetime(1899,12,30) + _timedelta(days=float(raw))).date().isoformat()
    except (ValueError, OverflowError):
        try:
            return _datetime.fromisoformat(raw.replace('Z', '+00:00')).date().isoformat()
        except ValueError:
            return None


def _nonnegative_integer(value):
    try:
        number = float(value)
        return int(number) if math.isfinite(number) and number >= 0 and number.is_integer() else None
    except (ValueError, TypeError, OverflowError):
        return None


def construir_torneos(libro, combates):
    tables, date1904, headers = _read_workbook_tables(libro)
    event_required = {'event','league','date','country_event'}
    has_type = bool({'tipo_evento','tip_evento'} & headers['event'])
    if not tables['event'] or not event_required.issubset(headers['event']) or not has_type:
        raise ValueError('La hoja event no contiene todas las columnas requeridas para la pestaña de torneos.')
    if not {'event','ID_MATCH','atleta','categoria'}.issubset(headers['results']):
        raise ValueError('La hoja results no contiene las columnas requeridas para contar inscripciones.')
    fights_by_event = _defaultdict(list)
    athletes_by_event = _defaultdict(set)
    valid_fights = set()
    for c in combates:
        event = _clean_cell(c.get('evento'))
        match_id = _clean_cell(c.get('id_combate'))
        winner, loser = _clean_cell(c.get('ganador')), _clean_cell(c.get('perdedor'))
        if not event or not match_id:
            continue
        valid_fights.add((event,match_id))
        match = {
            'id':match_id, 'categoria':_clean_cell(c.get('categoria')), 'ronda':_clean_cell(c.get('ronda')),
            'numero':_nonnegative_integer(c.get('numero')), 'ganador':winner, 'perdedor':loser,
            'calificable':booleano(c['calificable'])
        }
        fights_by_event[event].append(match)
        for athlete in (winner,loser):
            if athlete and not es_desert(athlete):
                athletes_by_event[event].add(athlete)
    registrations = _defaultdict(set)
    for row in tables['results']:
        event, match_id = _clean_cell(row.get('event')), _clean_cell(row.get('ID_MATCH'))
        athlete, category = _clean_cell(row.get('atleta')), _clean_cell(row.get('categoria'))
        if (event,match_id) in valid_fights and athlete and category and not es_desert(athlete):
            registrations[event].add((athlete,category))
    events = []
    seen = set()
    for row in tables['event']:
        name = _clean_cell(row.get('event'))
        if not name:
            continue
        if name in seen:
            raise ValueError('Hay dos eventos con el mismo nombre en la hoja event: ' + name)
        seen.add(name)
        events.append({
            'nombre':name, 'pais':_clean_cell(row.get('country_event')),
            'circuito':_clean_cell(row.get('league')), 'fecha':_excel_date(row.get('date'), date1904),
            'tipo_evento':_clean_cell(row.get('tipo_evento') or row.get('tip_evento')),
            'atletas':len(athletes_by_event[name]), 'inscripciones':len(registrations[name]), 'combates':fights_by_event[name]
        })
    missing = set(fights_by_event) - seen
    if missing:
        raise ValueError('Hay combates de eventos que no aparecen en la hoja event: ' + ', '.join(sorted(missing)[:5]))
    return events


def detalle_incidencias(incompletos, libro):
    """Ubica en la hoja results las filas señaladas por el motor, sin cambiar la validación."""
    def normal(value):
        result = _clean_cell(value)
        return '' if result.upper() in ('NA','NAN','#N/A','NULL') else result
    lines = []
    tables = None
    try:
        tables, _, _ = _read_workbook_tables(libro)
    except (OSError, ValueError, KeyError, _zipfile.BadZipFile, _ET.ParseError):
        pass
    for issue in incompletos[:10]:
        event, match_id = normal(issue.get('evento')), normal(issue.get('id_combate'))
        fields = ['Evento: '+(event or '(vacío)'), 'ID: '+(match_id or '(vacío)')]
        if tables is not None:
            rows = [r for r in tables['results'] if normal(r.get('event'))==event and normal(r.get('ID_MATCH'))==match_id]
            if rows:
                fields.append('filas en results: '+', '.join(str(r['_fila_hoja']) for r in rows[:12]))
                result_values = [normal(r.get('result')) for r in rows]
                participants = [normal(r.get('atleta')) for r in rows]
                causes = []
                if len(rows)!=2: causes.append(f'{len(rows)} filas; se requieren 2')
                if sorted(result_values)!=['LOSE','WIN']: causes.append('se requiere un WIN y un LOSE')
                if len(rows)==2 and participants[0]==participants[1]: causes.append('los participantes son iguales o están vacíos')
                if not event or not match_id: causes.append('falta evento o identificador')
                if event and not any(normal(e.get('event'))==event for e in tables['event']): causes.append('el evento no está en la hoja event')
                if causes: fields.append('revisar: '+ '; '.join(causes))
            else:
                fields.append('sin filas coincidentes localizadas')
        lines.append(' · '.join(fields))
    if len(incompletos)>10:
        lines.append(f'Se muestran 10 de {len(incompletos)} incidencias.')
    return '\n'.join(lines)


def construir(datos: Path, plantilla: Path, destino: Path):
    ranking = leer_csv(datos / 'ranking_conservador_beta31.csv')
    historial = leer_csv(datos / 'historial_completo.csv')
    combates = leer_csv(datos / 'combates_auditados.csv')
    pendientes = datos / 'combates_incompletos.csv'
    incompletos = leer_csv(pendientes) if pendientes.exists() else []
    if incompletos:
        detalle = detalle_incidencias(incompletos, datos.parent / 'resultados.xlsx')
        mensaje = f'Hay {len(incompletos)} identificadores de combate incompletos o inconsistentes; se conserva la publicación anterior.'
        raise ValueError(mensaje + ('\n' + detalle if detalle else ''))
    if not ranking or not combates:
        raise ValueError('La salida no contiene atletas o combates; se conserva la publicación anterior.')
    if any(es_desert(r.get('atleta')) for r in ranking):
        raise ValueError('El marcador DESERT aparece como atleta; se detiene la publicación.')

    excepciones = [c for c in combates if not booleano(c['calificable'])]
    sin_resolver = [c for c in excepciones if not (es_desert(c.get('ganador')) or es_desert(c.get('perdedor')))]
    if sin_resolver:
        raise ValueError(f'Hay {len(sin_resolver)} combates no calificables por datos distintos a DESERT; se conserva la publicación anterior.')

    por_atleta = defaultdict(list)
    historiales_invalidos = 0
    for h in historial:
        if es_desert(h.get('atleta')):
            historiales_invalidos += 1
            continue
        registro = {k: h.get(k, '') for k in ('fecha', 'torneo', 'circuito', 'categoria', 'ronda', 'id_combate', 'oponente', 'resultado')}
        for k in ('numero_combate', 'rating_previo', 'rating_actual', 'rd_previo', 'rd_actual', 'probabilidad'):
            registro[k] = numero(h.get(k))
        registro['calificable'] = booleano(h['calificable'])
        por_atleta[h['atleta']].append(registro)
    if historiales_invalidos:
        raise ValueError('El marcador DESERT tiene una ficha en el historial del motor.')

    atletas = []
    vistos = set()
    for r in ranking:
        atleta = (r.get('atleta') or '').strip()
        if not atleta or atleta in vistos:
            raise ValueError('El ranking contiene nombres vacíos o duplicados.')
        vistos.add(atleta)
        ficha = {k: r.get(k, '') for k in ('rama', 'pais', 'estatus')}
        ficha['atleta'] = atleta
        for k in ('rating', 'rd', 'conservador'):
            ficha[k] = numero(r.get(k))
        for k in ('combates', 'combates_calificables', 'victorias', 'derrotas', 'torneos', 'torneos_con_victoria'):
            ficha[k] = entero(r.get(k))
        ficha['historial'] = por_atleta.get(atleta, [])
        if len(ficha['historial']) != ficha['combates']:
            raise ValueError('Un conteo de combates no coincide con el historial.')
        atletas.append(ficha)
    if set(por_atleta) - vistos:
        raise ValueError('Hay historiales sin un atleta en el ranking.')
    n_calif = sum(booleano(c['calificable']) for c in combates)
    if sum(a['combates_calificables'] for a in atletas) != n_calif * 2:
        raise ValueError('Los combates calificables no cuadran con los historiales de ambos atletas.')

    fechas = [c['fecha'] for c in combates if c.get('fecha')]
    actualizado = datetime.now(ZoneInfo('America/Mexico_City')).strftime('%d/%m/%Y %H:%M')
    meta = {'fecha_actualizacion_cdmx': actualizado, 'fecha_ultimo_evento': max(fechas) if fechas else None,
            'eventos_con_combates': len({c['evento'] for c in combates}), 'combates_reconstruidos': len(combates),
            'combates_calificables': n_calif, 'registros_desert': len(excepciones), 'atletas': len(atletas),
            'metodologia': 'Glicko-2 experimental, actualización por evento y rama'}
    try:
        torneos = construir_torneos(datos.parent / 'resultados.xlsx', combates)
    except (_zipfile.BadZipFile, _ET.ParseError, KeyError) as exc:
        raise ValueError('No se pudo leer la información de torneos de la hoja descargada.') from exc
    html = plantilla.read_text(encoding='utf-8')
    if any(html.count(x) != 1 for x in ('__DATA__', '__COBERTURA__', '__INCIDENCIAS__', '__TORNEOS__')):
        raise ValueError('La plantilla HTML no contiene los marcadores esperados.')
    datos_seguros = json.dumps(atletas, ensure_ascii=False, separators=(',', ':')).replace('<', '\\u003c').replace('>', '\\u003e').replace('&', '\\u0026')
    torneos_seguros = json.dumps(torneos, ensure_ascii=False, separators=(',', ':')).replace('<', '\\u003c').replace('>', '\\u003e').replace('&', '\\u0026')
    cobertura = f"{meta['eventos_con_combates']} eventos · {len(combates):,} combates reconstruidos · {len(atletas):,} atletas"
    html = html.replace('__DATA__', datos_seguros).replace('__COBERTURA__', cobertura).replace('__INCIDENCIAS__', str(len(excepciones))).replace('__TORNEOS__', torneos_seguros)
    html = html.replace('Glicko-2 · Datos 2025–2026', 'Glicko-2 · Datos recopilados por Point Fight Club')
    html = html.replace('Fuente: base PFC-Elo 4.6; cálculos reproducidos con Glicko-2, períodos por evento.', 'Fuente: base de resultados de Point Fight Club; cálculos Glicko-2 por evento.')
    html = html.replace('</header>', f'<div class="note">Actualizado: {actualizado} · hora de Ciudad de México</div></header>', 1)
    previo = "Math.round(list.reduce((s,x)=>s+x.combates,0)/2).toLocaleString('es-MX')"
    actualizado_js = "new Set(list.flatMap(x=>x.historial.map(h=>JSON.stringify([h.torneo,h.id_combate])))).size.toLocaleString('es-MX')"
    if html.count(previo) != 1:
        raise ValueError('No se encontró el contador de combates de la plantilla.')
    html = html.replace(previo, actualizado_js)
    destino.mkdir(parents=True, exist_ok=True)
    (destino / 'index.html').write_text(html, encoding='utf-8')
    (destino / 'ranking.json').write_text(json.dumps(atletas, ensure_ascii=False, separators=(',', ':')), encoding='utf-8')
    (destino / 'torneos.json').write_text(json.dumps(torneos, ensure_ascii=False, separators=(',', ':')), encoding='utf-8')
    (destino / 'actualizacion.json').write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding='utf-8')
    return meta


if __name__ == '__main__':
    ap = argparse.ArgumentParser(description='Preparar el ranking público PFC.')
    ap.add_argument('--datos', required=True, type=Path)
    ap.add_argument('--plantilla', required=True, type=Path)
    ap.add_argument('--destino', required=True, type=Path)
    args = ap.parse_args()
    try:
        print(json.dumps(construir(args.datos, args.plantilla, args.destino), ensure_ascii=False, indent=2))
    except (ValueError, OSError, KeyError) as e:
        raise SystemExit(f'No se publicó el ranking: {e}')
