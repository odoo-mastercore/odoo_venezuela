# -*- coding: utf-8 -*-
##############################################################################
# Author: Mastercore Sinapsys Global®
# Copyright: 2019-Present.
# License OPL-1 (Odoo Proprietary License v1.0)
# See https://www.odoo.com/documentation/master/legal/licenses.html
#
#
##############################################################################
from odoo import api, fields, models


class ResConfigSettings(models.TransientModel):
    _inherit = 'res.config.settings'

    l10n_ve_centralized_administration = fields.Boolean(
        related='company_id.l10n_ve_centralized_administration',
        readonly=False,
    )
    l10n_ve_show_centralized_administration = fields.Boolean(
        compute='_compute_l10n_ve_show_centralized_administration',
    )

    @api.depends('company_id.parent_id', 'company_id.child_ids')
    def _compute_l10n_ve_show_centralized_administration(self):
        for settings in self:
            company = settings.company_id
            settings.l10n_ve_show_centralized_administration = bool(company.child_ids and not company.parent_id)
