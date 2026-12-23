# -*- coding: utf-8 -*-
##############################################################################
# Author: Mastercore Sinapsys Global®
# Copyright: 2019-Present.
# License OPL-1 (Odoo Proprietary License v1.0)
# See https://www.odoo.com/documentation/master/legal/licenses.html
#
#
##############################################################################
from odoo import Command, _, api, fields, models
from odoo.exceptions import AccessError, UserError
from odoo.fields import Domain
from odoo.tools import format_date
import logging

_logger = logging.getLogger(__name__)

_SALE_BOOK_RELATION_FIELDS = {'journal_ids', 'invoice_ids', 'withholding_ids', 'sale_book_z_ids'}


class AccountVatLedger(models.Model):

    _name = "account.vat.ledger"
    _description = "Account VAT Ledger"
    _inherit = ['mail.thread']
    _order = 'date_from desc'

    _date_range_check = models.Constraint(
        'CHECK (date_from <= date_to)',
        'La fecha de inicio debe ser anterior a la fecha de fin.',
    )

    company_id = fields.Many2one(
        'res.company',
        string='Company',
        required=True,
        readonly=True,
        default=lambda self: self.env.company,
    )
    type = fields.Selection(
        [('sale', 'Sale'), ('purchase', 'Purchase')],
        "Type",
        required=True
    )
    date_from = fields.Date(
        string='Start Date',
        required=True,
    )
    date_to = fields.Date(
        string='End Date',
        required=True,
    )
    journal_ids = fields.Many2many(
        'account.journal', 'account_vat_ledger_journal_rel',
        'vat_ledger_id', 'journal_id',
        string='Journals',
        required=True,
    )
    state = fields.Selection(
        [('draft', 'Draft'), ('presented', 'Presented'), ('cancel', 'Cancel')],
        'State',
        required=True,
        default='draft'
    )
    note = fields.Html(
        "Notes"
    )

    # Computed fields
    name = fields.Char(
        'Title',
        compute='_compute_name'
    )
    reference = fields.Char(
        'Reference',
    )
    invoice_ids = fields.Many2many(
        'account.move',
        string="Invoices",
        compute="_compute_invoices",
        store=True
    )
    withholding_ids = fields.Many2many(
        'l10n_ve.payment.withholding',
        string="Withholdings",
        compute="_compute_invoices",
        store=True
    )

    sale_book_format = fields.Selection(
        selection=[
            ('documents', 'Forma libre / factura digital'),
            ('fiscal', 'Maquina fiscal con contingencia manual'),
            ('mixed', 'Maquina fiscal y factura digital / forma libre'),
        ],
        string='Formato de ventas',
        copy=True,
    )
    sale_book_scope = fields.Selection(
        [('own', 'Movimientos propios'), ('consolidated', 'Consolidado')],
        string='Alcance', default='own', required=True,
    )
    sale_book_can_consolidate = fields.Boolean(compute='_compute_sale_book_companies')
    sale_book_company_ids = fields.Many2many(
        'res.company', compute='_compute_sale_book_companies', string='Empresas del libro',
    )

    @api.model_create_multi
    def create(self, vals_list):
        defaults = self.default_get(['company_id', 'type', 'sale_book_format'])
        values = []
        for vals in vals_list:
            if vals.get('type', defaults.get('type')) == 'sale' and not vals.get('sale_book_format'):
                company = self.env['res.company'].browse(vals.get('company_id') or defaults['company_id'])
                vals = dict(vals, sale_book_format=defaults.get('sale_book_format') or company.l10n_ve_sale_vat_book_format)
            values.append(vals)
        return super().create(values)

    def _get_sale_book_emissions(self):
        self.ensure_one()
        return {
            'documents': ('manual', 'digital'),
            'fiscal': ('manual', 'fiscal'),
            'mixed': ('manual', 'digital', 'fiscal'),
        }[self.sale_book_format or 'documents']

    def _get_sale_book_companies(self):
        self.ensure_one()
        company = self.company_id
        if not company:
            return company
        if self.sale_book_scope == 'consolidated':
            if company.parent_id:
                raise UserError(_('El consolidado solo puede generarse desde la empresa principal.'))
            # Read hierarchy metadata only; financial records never use sudo.
            companies = self.env['res.company'].sudo().with_context(active_test=False).search([
                ('id', 'child_of', company.id),
            ])
        else:
            companies = company
        if not self.env.su and set(companies.ids) - set(self.env.user._get_company_ids()):
            raise AccessError(_('Necesita acceso a todas las sucursales para generar este libro completo.'))
        def tax_identity(item):
            return (
                item.partner_id.l10n_latam_identification_type_id.l10n_ve_code,
                ''.join(char for char in (item.vat or '') if char.isdigit()),
            )
        if self.sale_book_scope == 'consolidated' and any(
            not tax_identity(company)[1] or tax_identity(item) != tax_identity(company)
            for item in companies
        ):
            raise UserError(_('El consolidado requiere que la principal y sus sucursales compartan el RIF.'))
        return self.env['res.company'].browse(companies.ids)

    @api.depends('company_id', 'company_id.parent_id', 'company_id.child_ids', 'sale_book_scope', 'type')
    def _compute_sale_book_companies(self):
        for ledger in self:
            company = ledger.company_id
            ledger.sale_book_can_consolidate = bool(
                not company.parent_id and company.sudo().with_context(active_test=False).child_ids
            )
            ledger.sale_book_company_ids = ledger._get_sale_book_companies()

    def _get_sale_book_context(self):
        companies = self._get_sale_book_companies()
        return dict(self.env.context, allowed_company_ids=(self.company_id | companies).ids)

    @api.model
    def _get_sale_book_fields_spec(self, specification, company_ids):
        return {
            name: dict(spec, context=dict(spec.get('context') or {}, allowed_company_ids=company_ids))
            if name in _SALE_BOOK_RELATION_FIELDS else spec
            for name, spec in specification.items()
        }

    @api.readonly
    def web_read(self, specification):
        relations = _SALE_BOOK_RELATION_FIELDS.intersection(specification)
        if not self or not relations:
            return super().web_read(specification)

        self.check_access('read')
        consolidated = self.filtered(lambda book: book.sale_book_scope == 'consolidated')
        if not consolidated:
            return super().web_read(specification)

        values = super(AccountVatLedger, self - consolidated).web_read(specification)
        for books in consolidated.grouped('company_id').values():
            context = books[0]._get_sale_book_context()
            scoped = books.with_context(context)
            # A prior read with only the principal active may have cached incomplete relations.
            scoped.invalidate_recordset(list(relations))
            spec = self._get_sale_book_fields_spec(specification, context['allowed_company_ids'])
            values.extend(super(AccountVatLedger, scoped).web_read(spec))
        by_id = {value['id']: value for value in values}
        return [by_id[record.id] for record in self]

    def onchange(self, values, field_names, fields_spec):
        if not _SALE_BOOK_RELATION_FIELDS.intersection(fields_spec):
            return super().onchange(values, field_names, fields_spec)

        if self:
            self.ensure_one()
            self.check_access('read')
        current_type = self.type if self else self.env.context.get('default_type')
        current_scope = self.sale_book_scope if self else self.env.context.get('default_sale_book_scope')
        book_type = values.get('type', current_type)
        if book_type not in ('sale', 'purchase') or 'consolidated' not in (
            current_scope, values.get('sale_book_scope', current_scope),
        ):
            return super().onchange(values, field_names, fields_spec)

        default_company_id = self.company_id.id if self else self.env.context.get('default_company_id', self.env.company.id)
        company_id = values.get('company_id', default_company_id)
        company = self.env['res.company'].browse(company_id)
        if not company or company.parent_id:
            return super().onchange(values, field_names, fields_spec)

        book = self.new({'company_id': company_id, 'type': book_type, 'sale_book_scope': 'consolidated'})
        context = book._get_sale_book_context()
        # The field spec may still contain the company scope from before the onchange.
        spec = self._get_sale_book_fields_spec(fields_spec, context['allowed_company_ids'])
        return super(AccountVatLedger, self.with_context(context)).onchange(values, field_names, spec)

    def _get_sale_book_source_data(self):
        self.ensure_one()
        scoped = self.with_context(self._get_sale_book_context())
        if scoped.id and scoped.sale_book_scope == 'consolidated':
            scoped.invalidate_recordset(['journal_ids'])
        company_ids = scoped.env.context['allowed_company_ids']
        invoices = scoped.env['account.move'].search([
            ('company_id', 'in', company_ids), ('journal_id', 'in', scoped.journal_ids.ids),
            ('move_type', 'in', ['out_invoice', 'out_refund']),
            ('state', 'in', ['posted', 'cancel']), ('name', '!=', False),
            ('invoice_date', '>=', scoped.date_from), ('invoice_date', '<=', scoped.date_to),
        ], order='invoice_date, company_id, id')
        period = Domain.OR([
            [('date', '>=', scoped.date_from), ('date', '<=', scoped.date_to)],
            [('date', '=', False), ('payment_id.date', '>=', scoped.date_from),
             ('payment_id.date', '<=', scoped.date_to)],
        ])
        withholdings = scoped.env['l10n_ve.payment.withholding'].search(Domain.AND([
            [('company_id', 'in', company_ids), ('state', '!=', 'cancel'),
             ('payment_id.state', 'in', ['in_process', 'paid']),
             ('tax_id.l10n_ve_withholding_payment_type', '=', 'customer'),
             ('tax_id.l10n_ve_withholding_ingoing_type', '=', 'iva')], period,
        ]), order='date, id')
        return invoices, withholdings

    def _has_sale_book_fiscal_source(self):
        return False

    def _get_sale_book_fiscal_entries(self, invoices):
        """Optional integrations return fiscal rows and the covered invoice IDs."""
        return [], set(), []

    def _get_purchase_book_source_data(self):
        self.ensure_one()
        scoped = self.with_context(self._get_sale_book_context())
        if scoped.sale_book_scope == 'consolidated':
            if scoped.id:
                scoped.invalidate_recordset(['journal_ids'])
            journals = scoped.with_context(active_test=False).journal_ids
        else:
            journals = scoped.journal_ids
        companies = scoped.env.context['allowed_company_ids']
        invoices = scoped.env['account.move'].search([
            ('company_id', 'in', companies),
            ('journal_id', 'in', journals.ids),
            ('move_type', 'in', ('in_invoice', 'in_refund')),
            ('state', '=', 'posted'),
            ('date', '>=', scoped.date_from),
            ('date', '<=', scoped.date_to),
        ], order='invoice_date, id')
        period = Domain.OR([
            [('date', '>=', scoped.date_from), ('date', '<=', scoped.date_to)],
            [('date', '=', False), ('payment_id.date', '>=', scoped.date_from),
             ('payment_id.date', '<=', scoped.date_to)],
        ])
        vat_tax = Domain.OR([
            [('tax_id.l10n_ve_withholding_ingoing_type', '=', 'iva')],
            [('tax_id.l10n_ve_withholding_ingoing_type', '=', False),
             ('tax_id.l10n_ve_tax_type', '=', 'partner_tax')],
        ])
        withholdings = scoped.env['l10n_ve.payment.withholding'].search(Domain.AND([
            [('company_id', 'in', companies),
             ('payment_id.state', 'in', ('in_process', 'paid')),
             ('payment_id.move_id.state', '=', 'posted'),
             ('state', '!=', 'cancel'),
             ('tax_id.l10n_ve_withholding_payment_type', '=', 'supplier')],
            period,
            vat_tax,
        ]), order='date, id')
        return invoices, withholdings

    @api.depends('journal_ids', 'date_from', 'date_to', 'company_id', 'type', 'sale_book_scope')
    def _compute_invoices(self):
        for ledger in self:
            if not (ledger.company_id and ledger.date_from and ledger.date_to and ledger.type):
                ledger.invoice_ids = False
                ledger.withholding_ids = False
            elif ledger.type == 'sale':
                ledger.invoice_ids, ledger.withholding_ids = ledger._get_sale_book_source_data()
            else:
                ledger.invoice_ids, ledger.withholding_ids = ledger._get_purchase_book_source_data()

    @api.depends('type', 'reference')
    def _compute_name(self):
        for rec in self:
            if rec.type == 'sale':
                ledger_type = _('Ventas')
            elif rec.type == 'purchase':
                ledger_type = _('Compras')
            # Usar format_date para aplicar localización
            if rec.date_from and rec.date_to:
                name = _("Libro IVA ({0})  {1} - {2}").format(
                    ledger_type,
                    format_date(self.env, rec.date_from),
                    format_date(self.env, rec.date_to),
                )
            else:
                name = _("Libro IVA (%s)") % (ledger_type,)
            rec.name = name

 

    @api.onchange('company_id', 'type', 'sale_book_scope')
    def change_company(self):
        self.ensure_one()
        if self.type == 'sale' and self.state == 'draft':
            self.sale_book_format = self.company_id.l10n_ve_sale_vat_book_format
        if not self.sale_book_can_consolidate:
            self.sale_book_scope = 'own'
        context = self._get_sale_book_context()
        journals = self.env['account.journal'].with_context(
            context, active_test=self.type == 'purchase' and self.sale_book_scope != 'consolidated',
        ).search([
            ('type', '=', self.type), ('company_id', 'in', context['allowed_company_ids']),
        ])
        self.journal_ids = [Command.set(journals.ids)]

    def action_present(self):
        for ledger in self.filtered(lambda item: item.type == 'sale'):
            if not ledger.sale_book_format:
                ledger.sale_book_format = ledger.company_id.l10n_ve_sale_vat_book_format
            if ledger.sale_book_format != 'documents' and not ledger._has_sale_book_fiscal_source():
                raise UserError(_('El formato fiscal requiere una integracion de reportes Z instalada.'))
            ledger._get_sale_book_companies()
        for ledger in self.filtered(lambda item: item.type == 'purchase' and item.sale_book_scope == 'consolidated'):
            ledger._get_sale_book_companies()
        self.write({'state': 'presented'})

    def write(self, values):
        if {'sale_book_format', 'sale_book_scope'} & values.keys() and any(
            ledger.state != 'draft' and ('sale_book_scope' in values or ledger.type == 'sale')
            for ledger in self
        ):
            raise UserError(_('Restablezca el libro a borrador antes de cambiar su formato o alcance.'))
        return super().write(values)

    def action_cancel(self):
        self.write({'state': 'cancel'})

    def action_to_draft(self):
        self.write({'state': 'draft'})

    def action_print(self):
        self.ensure_one()
        model_name = \
            "l10n_ve_vat_ledger.action_account_vat_ledger_report_xlsx"
        report = self.env.ref(model_name)
        return report.report_action(self, data={'report_file': self.display_name})
