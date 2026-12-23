# -*- coding: utf-8 -*-
##############################################################################
# Author: Mastercore Sinapsys Global®
# Copyright: 2019-Present.
# License OPL-1 (Odoo Proprietary License v1.0)
# See https://www.odoo.com/documentation/master/legal/licenses.html
#
#
##############################################################################
from odoo import models, fields, api, _
from odoo.exceptions import UserError, ValidationError
from datetime import datetime
import logging
_logger = logging.getLogger(__name__)

class AccountMove(models.Model):
    _inherit = 'account.move'

    l10n_ve_vat_book_emission = fields.Selection(
        selection=[
            ('manual', 'Forma libre'),
            ('digital', 'Factura digital'),
            ('fiscal', 'Maquina fiscal'),
        ],
        string='Modalidad de emision',
        copy=True,
        tracking=True,
    )

    @api.onchange('journal_id', 'move_type')
    def _onchange_l10n_ve_vat_book_emission(self):
        for move in self.filtered(lambda m: m.move_type in ('out_invoice', 'out_refund')):
            move.l10n_ve_vat_book_emission = move._get_default_l10n_ve_vat_book_emission()

    @api.model_create_multi
    def create(self, vals_list):
        moves = super().create(vals_list)
        for move in moves.filtered(lambda m: m.move_type in ('out_invoice', 'out_refund')):
            mode = move._get_default_l10n_ve_vat_book_emission()
            if not move.l10n_ve_vat_book_emission or mode != 'manual':
                move.l10n_ve_vat_book_emission = mode
        return moves

    def write(self, vals):
        result = super().write(vals)
        if 'journal_id' in vals:
            for move in self.filtered(lambda m: m.move_type in ('out_invoice', 'out_refund')):
                mode = move._get_default_l10n_ve_vat_book_emission()
                if mode != 'manual' or 'l10n_ve_vat_book_emission' not in vals:
                    if move.l10n_ve_vat_book_emission != mode:
                        move.l10n_ve_vat_book_emission = mode
        return result

    def _get_default_l10n_ve_vat_book_emission(self):
        self.ensure_one()
        if self.move_type in ('out_invoice', 'out_refund') and (
            'pos_order_ids' in self._fields and self.sudo().pos_order_ids
        ):
            return 'fiscal'
        return 'manual'

    def _get_l10n_ve_vat_book_emission(self):
        self.ensure_one()
        emission = self._get_default_l10n_ve_vat_book_emission()
        return 'fiscal' if emission == 'fiscal' else self.l10n_ve_vat_book_emission or emission

    l10n_ve_purchase_type = fields.Selection(
        selection=[('national', 'Nacional'), ('import', 'Importación')],
        string='Tipo de compra',
        copy=True,
        tracking=True,
        help='Clasifica esta factura en el Libro IVA de compras, independientemente del proveedor.',
    )
    l10n_ve_show_vat_ledger_import_fields = fields.Boolean(
        compute="_compute_l10n_ve_show_vat_ledger_import_fields",
    )
    l10n_ve_importation_form_number = fields.Char(
        string="N.º de planilla aduanera",
        copy=False,
    )
    l10n_ve_importation_form_date = fields.Date(
        string="Fecha de planilla de importacion",
        copy=False,
    )
    l10n_ve_importation_file_number = fields.Char(
        string="No de expediente de importacion",
        copy=False,
    )

    @api.model
    def default_get(self, fields_list):
        values = super().default_get(fields_list)
        # Default only new records; historical purchases require an explicit classification.
        if 'l10n_ve_purchase_type' in fields_list:
            values.setdefault('l10n_ve_purchase_type', 'national')
        return values

    @api.depends('move_type', 'l10n_ve_purchase_type')
    def _compute_l10n_ve_show_vat_ledger_import_fields(self):
        for move in self:
            move.l10n_ve_show_vat_ledger_import_fields = bool(
                move.move_type in ('in_invoice', 'in_refund')
                and move.l10n_ve_purchase_type == 'import'
            )

    def _get_name_vat_ledger(self):
        return self.name

    def _get_igtf_amount(self):
        return 0

    def _get_igtf_amount_purchase(self):
        return 0

    def _get_reverse_name_vat_ledger(self):
        return self.reversed_entry_id.name

    def _get_debit_name_vat_ledger(self):
        return self.debit_origin_id.name
