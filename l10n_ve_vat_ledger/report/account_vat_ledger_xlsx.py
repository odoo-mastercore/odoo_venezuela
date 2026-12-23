# -*- coding: utf-8 -*-
##############################################################################
# Author: Mastercore Sinapsys Global®
# Copyright: 2019-Present.
# License OPL-1 (Odoo Proprietary License v1.0)
# See https://www.odoo.com/documentation/master/legal/licenses.html
#
#
##############################################################################
from collections import defaultdict
from re import search, sub
from datetime import datetime, timedelta
from odoo import models, fields, api, _
from odoo.exceptions import UserError
import json
# import time
import logging

_logger = logging.getLogger(__name__)

PURCHASE_VAT_BUCKETS = (16, 8, 'additional')
PURCHASE_VAT_RATES = {16: 16, 8: 8, 15: 'additional', 31: 'additional'}
PURCHASE_ADDITIONAL_LABEL = 'Alícuota Adicional (15% / 31%)'

class AccountVatLedgerXlsx(models.AbstractModel):
    _name = 'report.l10n_ve_vat_ledger.account_vat_ledger_xlsx'
    _inherit = 'report.report_xlsx.abstract'
    _description = "Xlsx Account VAT Ledger"



    def find_values(self, id, json_repr):
        results = []

        def _decode_dict(a_dict):
            try:
                results.append(a_dict[id])
            except KeyError:
                pass
            return a_dict
        # Return value ignored.
        json.loads(json_repr, object_hook=_decode_dict)
        return results

    def _get_vat_book_document_kind(self, move):
        if move.move_type in ("in_refund", "out_refund") and not move.debit_origin_id:
            return "credit_note"
        if move.debit_origin_id:
            return "debit_note"
        return "invoice"

    def _round_book_amount(self, amount):
        rounded = round(amount or 0.0, 2)
        return 0.0 if abs(rounded) < 0.005 else rounded

    def _get_sale_invoice_ledger_date(self, invoice):
        invoice_date = invoice.l10n_ve_invoice_date or invoice.invoice_date
        if isinstance(invoice_date, datetime):
            return invoice_date.date()
        return invoice_date

    def _get_move_vat_breakdown(self, move):
        """Return signed VAT buckets from posted tax lines.

        The VAT books must reflect the accounting move as posted. Using tax lines
        avoids recomputing taxes from invoice lines with a potentially different
        exchange rate or rounding path.
        """
        document_kind = self._get_vat_book_document_kind(move)
        sign = -1 if document_kind == "credit_note" else 1
        buckets = {
            16.0: {"base": 0.0, "tax": 0.0, "label": "16%"},
            8.0: {"base": 0.0, "tax": 0.0, "label": "8%"},
            15.0: {"base": 0.0, "tax": 0.0, "label": "15%"},
        }

        for tax_line in move.line_ids.filtered(lambda line: line.tax_line_id):
            rate = round(abs(float(tax_line.tax_line_id.amount or 0.0)), 2)
            if rate not in buckets:
                continue
            buckets[rate]["base"] += abs(tax_line.tax_base_amount or 0.0) * sign
            buckets[rate]["tax"] += abs(tax_line.balance or 0.0) * sign

        untaxed_total = abs(move.amount_untaxed_signed or 0.0) * sign
        taxable_base_total = sum(values["base"] for values in buckets.values())
        base_exempt = untaxed_total - taxable_base_total

        base_16 = self._round_book_amount(buckets[16.0]["base"])
        iva_16 = self._round_book_amount(buckets[16.0]["tax"])
        base_8 = self._round_book_amount(buckets[8.0]["base"])
        iva_8 = self._round_book_amount(buckets[8.0]["tax"])
        base_15 = self._round_book_amount(buckets[15.0]["base"])
        iva_15 = self._round_book_amount(buckets[15.0]["tax"])
        base_exempt = self._round_book_amount(base_exempt)

        return {
            "document_kind": document_kind,
            "sign": sign,
            "untaxed_total": self._round_book_amount(untaxed_total),
            "base_exempt": base_exempt,
            "base_16": base_16,
            "iva_16": iva_16,
            "alic_16": "16%" if base_16 else "",
            "base_8": base_8,
            "iva_8": iva_8,
            "alic_8": "8%" if base_8 else "",
            "base_15": base_15,
            "iva_15": iva_15,
            "alic_15": "15%" if base_15 else "",
        }

    def get_amount_base_amount(self, line, tax=False):
        # Convertir usando la API de currency para evitar búsquedas N+1 en res.currency.rate
        base_imponible = 0
        tax_amount = 0
        total = 0
        company_currency = line.move_id.company_currency_id
        if line.currency_id != company_currency:
            try:
                base_imponible = line.currency_id._convert(
                    line.price_subtotal,
                    company_currency,
                    line.move_id.company_id,
                    line.move_id.l10n_ve_invoice_date,
                )
            except Exception:
                # Fallback: usar el subtotal sin conversión
                base_imponible = line.price_subtotal
        else:
            base_imponible = line.price_subtotal
        tax_amount = round((base_imponible * (tax / 100)), 2) if tax else 0
        total = tax_amount + base_imponible
        return {
            'base_imponible': round(base_imponible, 2),
            'tax_amount': tax_amount,
            'total': total,
        }

    def _get_withholding_related_moves(self, withholding):
        """Return related invoices/credit notes linked to a withholding.

        Priority:
        1) VAT tax move lines linked to the withholding (`l10n_ve_move_line_taxes_ids`)
        2) Explicit M2M link invoice<->withholding (`account.move.l10n_ve_withholding_ids`)
        3) Payment invoices as compatibility fallback.
        """
        related_moves = self.env["account.move"]

        # Primary relation in l10n_ve_withholding for VAT flows.
        if "l10n_ve_move_line_taxes_ids" in withholding._fields:
            related_moves |= withholding.l10n_ve_move_line_taxes_ids.mapped("move_id")

        # Explicit linkage persisted when posting payments with withholdings.
        related_moves |= self.env["account.move"].search(
            [("l10n_ve_withholding_ids", "in", withholding.id)]
        )

        # Backward compatibility with older data models.
        if "reconciled_invoice_ids" in withholding._fields:
            related_moves |= withholding.reconciled_invoice_ids
        if "invoice_ids" in withholding.payment_id._fields:
            related_moves |= withholding.payment_id.invoice_ids

        return related_moves.filtered(
            lambda move: move.move_type in ("in_invoice", "in_refund", "out_invoice", "out_refund")
        )

    def _get_withholding_docs_text(self, withholding, preferred_field="name"):
        """Return a safe string for affected documents in reports."""
        moves = self._get_withholding_related_moves(withholding)
        if not moves:
            return ""

        values = [value for value in moves.mapped(preferred_field) if value]
        if not values:
            fallback_field = "ref" if preferred_field == "name" else "name"
            values = [value for value in moves.mapped(fallback_field) if value]
        if not values:
            return ""
        # Keep insertion order while removing duplicates.
        return ", ".join(dict.fromkeys(values))

    def _get_sale_withholding_signed_amount(self, withholding):
        """Return withholding amount with sign for sales VAT ledger.

        Business rule: if withholding is associated to a credit note,
        amount must be negative.
        """
        amount = (
            withholding.amount
            if withholding.currency_id.id == withholding.company_id.currency_id.id
            else withholding.amount_company_currency
        )
        amount = abs(amount or 0.0)

        # Preferred source: withholding distribution lines (most reliable in runtime).
        try:
            withholding_data = withholding._get_withholding_lines()
        except Exception:
            withholding_data = {}
        if isinstance(withholding_data, dict):
            detail_lines = withholding_data.get("lines", [])
        elif isinstance(withholding_data, list):
            detail_lines = withholding_data
        else:
            detail_lines = []
        if any(line.get("move_type") in ("in_refund", "out_refund") for line in detail_lines):
            return -amount

        related_moves = self.env["account.move"]

        if "reconciled_invoice_ids" in withholding._fields:
            related_moves |= withholding.reconciled_invoice_ids
        if "invoice_ids" in withholding.payment_id._fields:
            related_moves |= withholding.payment_id.invoice_ids
        if "l10n_ve_move_line_taxes_ids" in withholding._fields:
            related_moves |= withholding.l10n_ve_move_line_taxes_ids.mapped("move_id")

        related_moves = related_moves.filtered(
            lambda move: move.move_type in ("in_invoice", "in_refund", "out_invoice", "out_refund")
        )
        if any(move.move_type in ("in_refund", "out_refund") for move in related_moves):
            return -amount
        return amount

    def _get_report_withholdings(self, ledger):
        """Exclude cancelled vouchers even for callers reading a saved book."""
        return ledger.withholding_ids.filtered(lambda line: line.state != 'cancel')

    def _is_import_purchase_move(self, move):
        return move.l10n_ve_purchase_type == 'import'

    def _get_purchase_book_invoices(self, invoices):
        return invoices.filtered(lambda move: any(
            line.display_type == 'product' and line.tax_ids
            for line in move.invoice_line_ids
        ))

    def _get_purchase_book_amounts(self, move, sign):
        excluded_balance = exempt_balance = 0.0
        for line in move.invoice_line_ids.filtered(lambda line: line.display_type == 'product'):
            if not line.tax_ids:
                excluded_balance += line.balance
                continue
            taxes = line.tax_ids.flatten_taxes_hierarchy()
            if all(tax.amount == 0.0 for tax in taxes) and any(
                tax.amount_type == 'percent' for tax in taxes
            ):
                exempt_balance += line.balance

        # Use posted balances in company currency and keep the fiscal sign for notes.
        balance_sign = -sign if move.move_type == 'in_refund' else sign
        return {
            'base_exempt': self._round_book_amount(balance_sign * exempt_balance),
            'reported_total': self._round_book_amount(-move.amount_total_signed - excluded_balance),
        }

    def _get_purchase_stacked_vat_shares(self, move, rates_by_tax):
        if not {15, 16}.issubset(rates_by_tax.values()):
            return {}
        base_lines, _tax_lines = move._get_rounded_base_and_tax_lines()
        amounts = defaultdict(lambda: [0.0, 0.0, 0.0, 0.0])
        for base_line in base_lines:
            taxes = [
                values for values in base_line['tax_details']['taxes_data']
                if rates_by_tax.get(values['tax'].id) in (15, 16)
            ]
            stacked = {rates_by_tax[values['tax'].id] for values in taxes} == {15, 16}
            for values in taxes:
                totals = amounts[values['tax'].id, values['group'].id]
                totals[0] += values['base_amount']
                totals[1] += values['tax_amount']
                if stacked:
                    totals[2] += values['base_amount']
                    totals[3] += values['tax_amount']

        currency = move.company_currency_id
        return {
            key: (stacked_base / base if not currency.is_zero(base) else 0.0,
                  stacked_tax / tax if not currency.is_zero(tax) else 0.0)
            for key, (base, tax, stacked_base, stacked_tax) in amounts.items()
            if not currency.is_zero(stacked_base) or not currency.is_zero(stacked_tax)
        }

    def _get_purchase_vat_parts(self, move, cache):
        if move.id in cache:
            return cache[move.id]
        tax_lines = move.line_ids.filtered(lambda line: line.tax_line_id.amount_type == 'percent')
        rates_by_tax = {
            tax.id: round(abs(tax.amount), 2) for tax in tax_lines.tax_line_id
        }
        stacked_shares = self._get_purchase_stacked_vat_shares(move, rates_by_tax)
        currency = move.company_currency_id
        parts = {}
        for line in tax_lines:
            rate = rates_by_tax[line.tax_line_id.id]
            if rate not in PURCHASE_VAT_RATES:
                continue
            base = abs(line.tax_base_amount)
            tax = abs(line.balance)
            base_share, tax_share = stacked_shares.get((line.tax_line_id.id, line.group_tax_id.id), (0.0, 0.0))
            stacked_base = currency.round(base * base_share)
            if rate == 16 and (base_share or tax_share):
                stacked_tax = currency.round(tax * tax_share)
                parts[line.id] = [
                    (16, base - stacked_base, tax - stacked_tax, {16}),
                    ('additional', stacked_base, stacked_tax, {31}),
                ]
            elif rate == 15 and (base_share or tax_share):
                # The overlapping base is already reported with the 16% part.
                labels = {31}
                if not currency.is_zero(base - stacked_base) or not currency.is_zero(tax * (1 - tax_share)):
                    labels.add(15)
                parts[line.id] = [('additional', base - stacked_base, tax, labels)]
            else:
                parts[line.id] = [(PURCHASE_VAT_RATES[rate], base, tax, {int(rate)})]

        cache[move.id] = parts
        return parts

    def _get_purchase_vat_breakdown(self, move, cache):
        kind = self._get_vat_book_document_kind(move)
        sign = -1 if kind == 'credit_note' else 1
        amounts = {rate: [0.0, 0.0, set()] for rate in PURCHASE_VAT_BUCKETS}
        for parts in self._get_purchase_vat_parts(move, cache).values():
            for rate, base, tax, labels in parts:
                amounts[rate][0] += sign * base
                amounts[rate][1] += sign * tax
                if base or tax:
                    amounts[rate][2].update(labels)

        result = {
            'document_kind': kind,
            **self._get_purchase_book_amounts(move, sign),
        }
        for rate, (base, tax, labels) in amounts.items():
            result['base_%s' % rate] = self._round_book_amount(base)
            result['iva_%s' % rate] = self._round_book_amount(tax)
            result['alic_%s' % rate] = ' / '.join('%s%%' % label for label in sorted(labels))
        return result

    def _get_purchase_withholding_amounts(self, withholding, cache, sites=None):
        currency = withholding.company_id.currency_id
        amount = currency.round(abs(withholding.amount))
        if not amount:
            return {}

        move_types = ('in_invoice', 'in_refund')
        companies = withholding.company_id if sites is None else sites
        tax_lines = withholding.l10n_ve_move_line_taxes_ids
        if not tax_lines:
            moves = self.env['account.move'].search([
                ('l10n_ve_withholding_ids', 'in', withholding.ids),
                ('move_type', 'in', move_types),
                ('state', '=', 'posted'),
                ('company_id', 'in', companies.ids),
            ])
            tax_lines = moves.line_ids.filtered(
                lambda line: line.id in self._get_purchase_vat_parts(line.move_id, cache)
            )

        weights = defaultdict(lambda: defaultdict(float))
        incomplete = False
        for line in tax_lines.sorted('id'):
            move = line.move_id
            if currency.is_zero(line.balance):
                continue
            if (move.move_type not in move_types or move.state != 'posted'
                    or move.company_id not in companies or not move.l10n_ve_purchase_type):
                incomplete = True
                break
            site = move._get_l10n_ve_purchase_site() if sites is not None else withholding.company_id
            if site not in companies:
                incomplete = True
                break
            parts = self._get_purchase_vat_parts(move, cache).get(line.id)
            if not parts:
                incomplete = True
                break
            kind = self._get_vat_book_document_kind(move)
            scope = 'import' if self._is_import_purchase_move(move) else kind
            sign = -1 if kind == 'credit_note' else 1
            for rate, _base, tax, _labels in parts:
                if tax:
                    weights[scope, rate, sign][site.id] += abs(tax)

        total_weight = sum(sum(site_weights.values()) for site_weights in weights.values())
        if incomplete or not total_weight:
            raise UserError(_(
                'No se pudo desglosar la retención IVA %(number)s (ID %(id)s). '
                'Revise sus apuntes de IVA vinculados y el tipo de compra de los documentos.',
                number=withholding.name or '/',
                id=withholding.id,
            ))

        # Keep each fiscal bucket's total while assigning its rounded shares to sites.
        amounts = defaultdict(lambda: defaultdict(float))
        allocated = weight_sum = 0.0
        for (scope, rate, sign), site_weights in weights.items():
            for site_id, weight in site_weights.items():
                weight_sum += weight
                cumulative = currency.round(amount * weight_sum / total_weight)
                amounts[site_id][scope, rate] += sign * currency.round(cumulative - allocated)
                allocated = cumulative
        return amounts if sites is not None else amounts[withholding.company_id.id]

    def _get_purchase_book_columns(self):
        return [
            ('operation', 'Nro Oper.'),
            ('date', 'Fecha de la Factura o Documento'),
            ('document_type', 'Tipo de Documento'),
            ('document', 'Número de Documento'),
            ('control', 'Número de Control'),
            ('voucher', 'Número de Comprobante'),
            ('affected_document', 'Número Factura Afectada'),
            ('partner', 'Nombre o Razón Social'),
            ('vat', 'RIF'),
            ('total', 'Total Compras Bs. Incluyendo IVA.'),
            ('import_exempt', 'Compras Exentas o Exoneradas (No Gravadas)'),
            ('import_base', 'Base Imponible'),
            ('import_rate', '% Alic.'),
            ('import_tax', 'Imp. I.V.A.'),
            ('internal_exempt', 'Compras internas exentas, exoneradas o no sujetas a IVA'),
            ('base_16', 'Base Imponible'),
            ('alic_16', 'Alícuota 16%'),
            ('iva_16', 'Imp. I.V.A.'),
            ('base_8', 'Base Imponible'),
            ('alic_8', 'Alícuota 8%'),
            ('iva_8', 'Imp. I.V.A.'),
            ('base_additional', 'Base Imponible'),
            ('alic_additional', PURCHASE_ADDITIONAL_LABEL),
            ('iva_additional', 'Imp. I.V.A.'),
            ('withheld', 'I.V.A. Retenido por el comprador'),
        ]

    def _get_purchase_book_lines(self, ledger, sites=None):
        invoices, withholdings = ledger._get_purchase_book_source_data()
        invoices = self._get_purchase_book_invoices(invoices)
        unclassified = invoices.filtered(
            lambda move: not move.l10n_ve_purchase_type
        )
        if unclassified:
            raise UserError(_(
                'Clasifique como Nacional o Importación las siguientes compras '
                'antes de imprimir el libro: %s',
                ', '.join('%s (ID %s)' % (move.display_name, move.id)
                          for move in unclassified[:10]),
            ))
        missing_forms = invoices.filtered(
            lambda move: self._is_import_purchase_move(move)
            and not (move.l10n_ve_importation_form_number or '').strip()
        )
        if missing_forms:
            raise UserError(_(
                'Registre el número de planilla aduanera de las siguientes '
                'importaciones antes de imprimir el libro: %s',
                ', '.join('%s (ID %s)' % (move.display_name, move.id)
                          for move in missing_forms[:10]),
            ))

        lines = []
        vat_parts_cache = {}
        labels = {
            'invoice': 'Factura',
            'credit_note': 'Nota de Crédito',
            'debit_note': 'Nota de Débito',
        }
        for move in invoices:
            site = move._get_l10n_ve_purchase_site() if sites is not None else move.company_id
            if sites is not None and site not in sites:
                raise UserError(_(
                    'La sede de compra de %(invoice)s (ID %(id)s) no pertenece a este consolidado.',
                    invoice=move.display_name, id=move.id,
                ))
            breakdown = self._get_purchase_vat_breakdown(move, vat_parts_cache)
            is_import = self._is_import_purchase_move(move)
            origin = move.debit_origin_id or move.reversed_entry_id
            partner = move.partner_id
            values = {
                'date': move.invoice_date or move.date,
                'document_type': labels[breakdown['document_kind']],
                'document': (move.l10n_ve_importation_form_number or '').strip()
                if is_import else (move.ref or ''),
                'control': move.l10n_ve_control_number or '',
                'affected_document': origin.ref or '' if origin else '',
                'partner': 'Importación' if is_import else (partner.name or ''),
                'vat': '%s-%s' % (
                    partner.l10n_latam_identification_type_id.l10n_ve_code or '',
                    partner.vat or '',
                ),
                'total': breakdown['reported_total'],
                'internal_exempt': 0.0 if is_import else breakdown['base_exempt'],
                'import_exempt': breakdown['base_exempt'] if is_import else 0.0,
                'import_base': 0.0,
                'import_rate': '',
                'import_tax': 0.0,
                'withheld': 0.0,
            }
            rates = []
            for rate in PURCHASE_VAT_BUCKETS:
                base_key, tax_key, rate_key = (
                    'base_%s' % rate, 'iva_%s' % rate, 'alic_%s' % rate
                )
                values[base_key] = 0.0 if is_import else breakdown[base_key]
                values[tax_key] = 0.0 if is_import else breakdown[tax_key]
                values[rate_key] = '' if is_import else breakdown[rate_key]
                if is_import:
                    values['import_base'] += breakdown[base_key]
                    values['import_tax'] += breakdown[tax_key]
                    if breakdown[rate_key]:
                        rates.append(breakdown[rate_key])
            values['import_rate'] = rates[0] if len(rates) == 1 else ('Varias' if rates else '')
            lines.append({
                'values': values, 'id': move.id, 'kind': 'invoice',
                'is_import': is_import, 'breakdown': breakdown, 'site_id': site.id,
            })

        for retention in withholdings:
            partner = retention.partner_id
            amounts = self._get_purchase_withholding_amounts(retention, vat_parts_cache, sites=sites)
            if sites is None:
                amounts = {retention.company_id.id: amounts}
            for site_id, distribution in amounts.items():
                lines.append({
                    'values': {
                        'date': retention.date or retention.payment_id.date,
                        'document_type': 'Retención',
                        'voucher': retention.name or '',
                        'partner': partner.name or '',
                        'vat': '%s-%s' % (
                            partner.l10n_latam_identification_type_id.l10n_ve_code or '',
                            partner.vat or '',
                        ),
                        'withheld': self._round_book_amount(sum(distribution.values())),
                    },
                    'id': retention.id, 'kind': 'withholding', 'distribution': distribution,
                    'site_id': site_id,
                })
        return sorted(lines, key=lambda line: (
            line['values']['date'], line['kind'], line['id'], line['site_id'],
        ))

    def _generate_purchase_xlsx_report(self, workbook, ledger):
        ledger = ledger.with_context(ledger._get_sale_book_context())
        report = self.with_context(ledger.env.context)
        if ledger.sale_book_scope != 'consolidated':
            lines = report._get_purchase_book_lines(ledger)
            return report._write_purchase_book_sheet(workbook, ledger, ledger.company_id, lines, ledger.name[:31])

        sites = ledger.env.companies
        site_names = {site.id: site.name for site in sites}
        site_names[ledger.company_id.id] = _('Principal')
        lines = report._get_purchase_book_lines(ledger, sites=sites)
        lines_by_site = defaultdict(list)
        for line in lines:
            line['values']['branch'] = site_names[line['site_id']]
            lines_by_site[line['site_id']].append(line)

        report._write_purchase_book_sheet(
            workbook, ledger, ledger.company_id, lines, _('Consolidado'), consolidated=True,
        )
        for site in sites:
            report._write_purchase_book_sheet(
                workbook, ledger, site, lines_by_site[site.id], site_names[site.id],
            )

    def _add_vat_book_sheet(self, workbook, sheet_name):
        base_name = sub(r"[\[\]:*?/\\]", " ", sheet_name)[:31].strip(" '") or _('Libro IVA')
        used_names = {sheet.get_name().casefold() for sheet in workbook.worksheets()}
        candidate = base_name
        ordinal = 2
        while candidate.casefold() in used_names:
            suffix = ' (%s)' % ordinal
            candidate = base_name[:31 - len(suffix)] + suffix
            ordinal += 1
        return workbook.add_worksheet(candidate)

    def _write_purchase_book_sheet(self, workbook, ledger, company, lines, sheet_name, consolidated=False):
        columns = self._get_purchase_book_columns()
        if consolidated:
            columns.insert(2, ('branch', _('Principal / sucursal')))
        positions = {key: index for index, (key, label) in enumerate(columns)}
        sheet = self._add_vat_book_sheet(workbook, sheet_name)
        header = workbook.add_format({
            'bold': True, 'border': 1, 'align': 'center', 'valign': 'vcenter',
            'fg_color': '#a64d79', 'font_color': 'white', 'text_wrap': True,
        })
        title = workbook.add_format({'bold': True, 'border': 1})
        text = workbook.add_format({'border': 1, 'align': 'center'})
        number = workbook.add_format({
            'border': 1, 'align': 'center', 'num_format': '#,##0.00',
        })
        date = workbook.add_format({
            'border': 1, 'align': 'center', 'num_format': 'dd-mm-yyyy',
        })
        total_format = workbook.add_format({
            'border': 1, 'bold': True, 'fg_color': '#f0f0f0',
            'num_format': '#,##0.00',
        })
        numeric_keys = {
            'total', 'internal_exempt', 'import_exempt', 'import_base',
            'import_tax', 'base_16', 'iva_16', 'base_8', 'iva_8',
            'base_additional', 'iva_additional', 'withheld',
        }
        for key, column in positions.items():
            width = 9 if key == 'operation' else 20
            if key in ('partner', 'branch'):
                width = 38
            elif key in numeric_keys:
                width = 24
            sheet.set_column(column, column, width)
        sheet.merge_range('A1:D1', company.name, title)
        sheet.merge_range('A2:D2', '%s-%s' % (
            company.l10n_latam_identification_type_id.l10n_ve_code or '',
            company.vat or '',
        ), title)
        sheet.merge_range('A3:G3', ', '.join(filter(None, (
            company.street, company.city, company.state_id.name,
        ))), title)
        sheet.merge_range('A4:D4', ledger.name, title)
        sheet.merge_range(3, positions['import_exempt'], 3,
                          positions['import_tax'], 'Importaciones', header)
        sheet.merge_range(3, positions['internal_exempt'], 3,
                          positions['iva_additional'], 'Compras Internas', header)
        sheet.set_row(4, 65)
        for column, (key, label) in enumerate(columns):
            sheet.write(4, column, label, header)

        totals = dict.fromkeys(numeric_keys, 0.0)
        for row, entry in enumerate(lines, start=5):
            values = entry['values']
            for column, (key, label) in enumerate(columns):
                value = row - 4 if key == 'operation' else values.get(key, '')
                style = date if key == 'date' else (number if key in numeric_keys else text)
                sheet.write(row, column, value, style)
                if key in numeric_keys and isinstance(value, (int, float)):
                    totals[key] += value

        total_row = 5 + len(lines)
        for column, (key, label) in enumerate(columns):
            value = 'TOTAL' if key == 'partner' else (
                self._round_book_amount(totals[key]) if key in totals else ''
            )
            sheet.write(total_row, column, value, total_format)
        self._write_purchase_book_summary(
            sheet, total_row + 5, positions, lines,
            header, title, number, total_format,
        )

    def _write_purchase_book_summary(
        self, sheet, row, positions, lines, header, title, number, total_format
    ):
        label_column = positions['partner']
        total_column = positions['import_base']
        base_column = total_column + 1
        tax_column = base_column + 1
        withheld_column = base_column + 2
        third_party_column = base_column + 3
        sheet.merge_range(row, label_column, row, total_column - 1,
                          'RESUMEN GENERAL', header)
        for column, label in (
            (total_column, 'Total Compras Incluyendo IVA'),
            (base_column, 'Base Imponible'),
            (tax_column, 'Crédito fiscal'),
            (withheld_column, 'IVA retenido por el comprador'),
            (third_party_column, 'IVA retenido a terceros'),
        ):
            sheet.write(row, column, label, header)

        amounts = defaultdict(lambda: [0.0, 0.0, 0.0])
        for entry in lines:
            if entry['kind'] == 'withholding':
                for key, withheld in entry['distribution'].items():
                    amounts[key][2] += withheld
                continue
            scope = 'import' if entry['is_import'] else entry['breakdown']['document_kind']
            breakdown = entry['breakdown']
            for rate in ('exempt', *PURCHASE_VAT_BUCKETS):
                base_key = 'base_exempt' if rate == 'exempt' else 'base_%s' % rate
                bucket = amounts[scope, rate]
                bucket[0] += breakdown[base_key]
                if rate != 'exempt':
                    bucket[1] += breakdown['iva_%s' % rate]

        summary = [
            ('Total Compras Internas NO Gravadas', amounts['invoice', 'exempt']),
            ('Total Notas de Crédito NO Gravadas', amounts['credit_note', 'exempt']),
            ('Total Notas de Débito NO Gravadas', amounts['debit_note', 'exempt']),
            ('Total Importaciones Exentas o Exoneradas', amounts['import', 'exempt']),
            ('Total Compras de Importación Gravadas', tuple(
                sum(amounts['import', rate][index] for rate in PURCHASE_VAT_BUCKETS)
                for index in (0, 1, 2)
            )),
        ]
        for kind, label in (
            ('invoice', 'Total Compras Internas'),
            ('credit_note', 'Total Notas de Crédito aplicadas en Compras'),
            ('debit_note', 'Total Notas de Débito aplicadas en Compras'),
        ):
            for rate in PURCHASE_VAT_BUCKETS:
                suffix = PURCHASE_ADDITIONAL_LABEL if rate == 'additional' else '%s%%' % rate
                summary.append(('%s %s' % (label, suffix), amounts[kind, rate]))

        summary.append(('Total', tuple(
            sum(values[index] for _label, values in summary) for index in (0, 1, 2)
        )))
        for offset, (label, (base, tax, withheld)) in enumerate(summary, start=1):
            last_row = offset == len(summary)
            style = total_format if last_row else number
            sheet.merge_range(row + offset, label_column, row + offset,
                              total_column - 1, label, total_format if last_row else title)
            sheet.write(row + offset, total_column, self._round_book_amount(base + tax), style)
            sheet.write(row + offset, base_column, self._round_book_amount(base), style)
            sheet.write(row + offset, tax_column, self._round_book_amount(tax), style)
            sheet.write(row + offset, withheld_column, self._round_book_amount(withheld), style)
            sheet.write(row + offset, third_party_column, 0, style)

    def generate_xlsx_report(self, workbook, data, account_vat):
        for ledger in account_vat:
            if ledger.type == 'purchase':
                self._generate_purchase_xlsx_report(workbook, ledger)
            else:
                self._generate_sale_xlsx_report(workbook, ledger)
