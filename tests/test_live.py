# -*- coding: utf-8 -*-
import json
from datetime import datetime, timedelta
from unittest.mock import patch

from odoo import fields
from odoo.tests import HttpCase, tagged

from odoo.addons.isd_omnichat.models.account import OmnichatAccount
from odoo.addons.isd_omnichat.services import providers
from odoo.addons.isd_omnichat.services.providers import HANDOFF_PAYLOAD

from .common import FakeResponse, OmnichatCase

# Monday 7 December 2026, in Vietnam (UTC+7)
MONDAY_10 = datetime(2026, 12, 7, 3, 0)
MONDAY_20 = datetime(2026, 12, 7, 13, 0)
SATURDAY_10 = datetime(2026, 12, 12, 3, 0)


def office_hours(env, name='Mon-Fri 8-18'):
    return env['resource.calendar'].create({
        'name': name, 'tz': 'Asia/Ho_Chi_Minh',
        'attendance_ids': [(5, 0, 0)] + [
            (0, 0, {'name': 'Day %s' % day, 'dayofweek': str(day), 'hour_from': 8, 'hour_to': 18,
                    'day_period': 'morning'})
            for day in range(5)],
    })


def ai_on(account_model):
    return patch.object(type(account_model), '_compute_ai_available',
                        lambda self: self.update({'ai_available': True}))


@tagged('post_install', '-at_install')
class TestLiveHours(OmnichatCase):

    def tg_ok(self, net):
        counter = {'n': 0}

        def reply(*args, **kwargs):
            counter['n'] += 1
            return FakeResponse({'ok': True, 'result': {'message_id': counter['n']}})
        net.on('sendMessage', reply)

    def sent_texts(self, net):
        return [c['json']['text'] for c in net.sent('sendMessage')]

    def test_hours_follow_the_schedule_and_holidays(self):
        self.telegram.live_calendar_id = office_hours(self.env)
        self.assertTrue(self.telegram._omni_is_live_now(MONDAY_10))
        self.assertFalse(self.telegram._omni_is_live_now(MONDAY_20))
        self.assertFalse(self.telegram._omni_is_live_now(SATURDAY_10))
        self.env['resource.calendar.leaves'].create({
            'name': 'Holiday', 'calendar_id': self.telegram.live_calendar_id.id,
            'date_from': datetime(2026, 12, 6, 17, 0), 'date_to': datetime(2026, 12, 7, 16, 59)})
        self.assertFalse(self.telegram._omni_is_live_now(MONDAY_10), 'a public holiday is outside the hours')
        self.assertTrue(self.zalo._omni_is_live_now(SATURDAY_10), 'no schedule: always someone there')

    def test_handoff_outside_hours_stays_with_ai(self):
        self.telegram.write({'ai_enabled': True, 'handoff_label': 'Gặp nhân viên',
                             'handoff_message': 'Nhân viên sẽ trả lời ngay.', 'offhours_message': 'Ngoài giờ ạ.',
                             'live_calendar_id': office_hours(self.env).id})
        with ai_on(self.env['omnichat.account']), \
                patch.object(OmnichatAccount, '_omni_is_live_now', return_value=False), \
                patch.object(type(self.Conversation), '_omni_ai_answer', return_value='AI answer'), \
                self.network() as net:
            self.tg_ok(net)
            self.receive(self.telegram, [providers.event('message', user_id='1', name='A', text='Giá?', msg_id='1')])
            conv = self.Conversation.search([('account_id', '=', self.telegram.id)])
            self.receive(self.telegram, [providers.event('postback', user_id='1', payload=HANDOFF_PAYLOAD,
                                                         msg_id='2')])
            self.assertEqual(conv.mode, 'ai', 'nobody is there: AI keeps answering')
            self.assertEqual(self.sent_texts(net), ['AI answer', 'Ngoài giờ ạ.'])
            self.assertIn('The customer asked for a person outside live chat hours.',
                          conv.message_ids.filtered(lambda m: m.direction == 'note').mapped('body'))
            if 'isd.ai.chatbot.conversation' in self.env:
                self.assertEqual(conv._omni_ai_conversation().lead_state, 'collecting',
                                 'the next message with a phone number becomes a lead')

    def test_handoff_inside_hours_goes_to_a_person(self):
        self.telegram.write({'ai_enabled': True, 'handoff_message': 'Nhân viên sẽ trả lời ngay.'})
        with ai_on(self.env['omnichat.account']), \
                patch.object(OmnichatAccount, '_omni_is_live_now', return_value=True), \
                patch.object(type(self.Conversation), '_omni_ai_answer', return_value='AI answer'), \
                self.network() as net:
            self.tg_ok(net)
            self.receive(self.telegram, [providers.event('message', user_id='1', text='gặp nhân viên', msg_id='1')])
        conv = self.Conversation.search([('account_id', '=', self.telegram.id)])
        self.assertEqual(conv.mode, 'human')

    def test_after_hours_ai_takes_back_an_idle_conversation_only(self):
        self.telegram.write({'ai_enabled': True})
        with ai_on(self.env['omnichat.account']), \
                patch.object(type(self.Conversation), '_omni_ai_answer', return_value='AI answer'), \
                self.network() as net:
            self.tg_ok(net)
            with patch.object(OmnichatAccount, '_omni_is_live_now', return_value=True):
                self.receive(self.telegram, [providers.event('message', user_id='1', text='Hi', msg_id='1')])
                conv = self.Conversation.search([('account_id', '=', self.telegram.id)])
                conv.with_user(self.agent).action_send_message('Em chào anh')
                self.assertEqual(conv.mode, 'human')
            with patch.object(OmnichatAccount, '_omni_is_live_now', return_value=False):
                self.receive(self.telegram, [providers.event('message', user_id='1', text='Còn đó không', msg_id='2')])
                self.assertEqual(conv.mode, 'human', 'the agent wrote minutes ago: they keep the chat')
                conv.message_ids.filtered(lambda m: m.author_kind == 'agent').date = \
                    fields.Datetime.now() - timedelta(hours=2)
                self.receive(self.telegram, [providers.event('message', user_id='1', text='Alo?', msg_id='3')])
                self.assertEqual(conv.mode, 'ai', 'after hours and nobody there: AI answers')
            self.assertEqual(self.sent_texts(net)[-1], 'AI answer')

    def test_after_hours_without_ai_says_so_once(self):
        self.telegram.write({'offhours_message': 'Ngoài giờ ạ.'})
        with patch.object(OmnichatAccount, '_omni_is_live_now', return_value=False), self.network() as net:
            self.tg_ok(net)
            for n in range(3):
                self.receive(self.telegram, [providers.event('message', user_id='1', text='Hi %s' % n,
                                                             msg_id=str(n))])
            self.assertEqual(self.sent_texts(net), ['Ngoài giờ ạ.'], 'once, not on every message')
        conv = self.Conversation.search([('account_id', '=', self.telegram.id)])
        self.assertEqual(conv.mode, 'human')


@tagged('post_install', '-at_install')
class TestAiLead(OmnichatCase):

    def setUp(self):
        super().setUp()
        if 'isd.ai.chatbot.conversation' not in self.env:
            self.skipTest('AI Chatbot is not installed')

    def test_details_ai_collects_reach_the_inbox_and_crm(self):
        self.zalo.ai_enabled = True
        with self.network() as net:
            net.on('/message/cs', FakeResponse({'error': 0, 'data': {'message_id': 'x'}}))
            net.on('/oa/user/detail', FakeResponse({'error': -201, 'message': 'no permission'}))
            self.receive(self.zalo, [providers.event('message', user_id='z1', text='gặp nhân viên tư vấn',
                                                     msg_id='1')])
            conv = self.Conversation.search([('account_id', '=', self.zalo.id)])
            # Outside the hours the handoff asks for details; inside, AI Chatbot's own flow does the same
            conv.mode = 'ai'
            conv._omni_ai_conversation().lead_state = 'collecting'
            self.receive(self.zalo, [providers.event(
                'message', user_id='z1', text='Mình là Trần Thị Lan, sđt 0909123456, cần tư vấn in ảnh',
                msg_id='2')])
        self.assertEqual(conv.phone, '0909123456')
        lead = conv.get_thread()['conversation']['ai_lead']
        self.assertEqual(lead['phone'], '0909123456')
        self.assertTrue(lead['can_open'])
        action = conv.action_create_lead()
        crm = self.env['crm.lead'].browse(action['res_id'])
        self.assertEqual(crm.phone, '0909123456')
        self.assertEqual(conv._omni_ai_lead().crm_lead_id, crm, 'the AI lead and the conversation share one CRM lead')


@tagged('post_install', '-at_install')
class TestWebsiteChat(HttpCase):

    def setUp(self):
        super().setUp()
        if 'isd.ai.chatbot.conversation' not in self.env:
            self.skipTest('AI Chatbot is not installed')
        self.agent = self.env['res.users'].with_context(no_reset_password=True).create({
            'name': 'Web Agent', 'login': 'web_agent', 'email': 'web@example.com',
            'groups_id': [(6, 0, [self.env.ref('isd_omnichat.group_omnichat_agent').id])],
        })
        self.account = self.env['omnichat.account'].create({
            'name': 'Website', 'platform': 'website', 'user_ids': [(6, 0, self.agent.ids)]})
        self.sid = 'a' * 28 + 'b7c9'

    def api(self, path, **body):
        res = self.url_open('/isd_ai_chatbot/api/%s' % path, data=json.dumps(dict(body, session_id=self.sid)),
                            headers={'Content-Type': 'application/json'})
        self.assertEqual(res.status_code, 200, res.text)
        return res.json()

    def conv(self):
        return self.env['omnichat.conversation'].search([('account_id', '=', self.account.id)])

    def test_one_website_account(self):
        self.assertTrue(self.account.ai_enabled, 'AI answers the widget whenever a person is not')
        with self.assertRaises(Exception):
            self.env['omnichat.account'].create({'name': 'Website 2', 'platform': 'website'})

    def test_visitor_chats_with_ai_then_with_a_person(self):
        self.assertTrue(self.url_open('/isd_ai_chatbot/api/config').json()['liveChat'])
        data = self.api('chat', message='Xin chào')
        self.assertFalse(data['live'])
        conv = self.conv()
        self.assertEqual(conv.name, 'Web visitor B7C9')
        self.assertEqual(conv.message_ids.mapped('author_kind'), ['customer', 'bot'], 'AI answers show in the inbox')

        data = self.api('chat', message='Cho mình gặp nhân viên')
        self.assertTrue(data['showLeadForm'] and data['liveAvailable'])
        self.assertIn('nhân viên sẽ vào chat', data['reply'])

        data = self.api('lead', name='Nguyễn Văn Bình', phone='0912 345 678', email='binh@example.com')
        self.assertTrue(data['live'])
        self.assertEqual((conv.name, conv.mode, conv.phone), ('Nguyễn Văn Bình', 'human', '0912 345 678'))
        self.assertEqual(conv.partner_id.email, 'binh@example.com')
        self.assertEqual(conv.get_thread()['conversation']['ai_lead']['name'], 'Nguyễn Văn Bình')

        # The agent answers in the inbox; the widget fetches it
        seen = data['lastId']
        conv.with_user(self.agent).action_send_message('Chào anh Bình, em hỗ trợ anh ạ')
        history = self.api('history', after_id=seen)
        self.assertTrue(history['live'])
        self.assertEqual([(m['role'], m['text']) for m in history['messages']],
                         [('agent', 'Chào anh Bình, em hỗ trợ anh ạ')])

        # The visitor's next message goes to the person, not to AI
        chat = conv._omni_ai_conversation()
        data = self.api('chat', message='Mình cần in 50 ảnh')
        self.assertTrue(data['live'])
        self.assertEqual(data['reply'], '')
        self.assertEqual(chat.message_ids.sorted('id')[-1].role, 'user')
        self.assertEqual(conv.message_ids.sorted('id')[-1].body, 'Mình cần in 50 ảnh')

        # A file from the agent reaches the widget as a link
        attachment = self.env['ir.attachment'].with_user(self.agent).create(
            {'name': 'bang-gia.pdf', 'raw': b'%PDF', 'mimetype': 'application/pdf'})
        conv.with_user(self.agent).action_send_message('', [attachment.id])
        last = chat.message_ids.sorted('id')[-1]
        self.assertIn('bang-gia.pdf', last.content)
        self.assertIn('access_token=', last.content)

        # The whole chat comes back after a page reload
        history = self.api('history')
        self.assertEqual([m['role'] for m in history['messages']][:2], ['user', 'bot'])

    def test_outside_hours_the_form_is_a_call_back(self):
        with patch.object(OmnichatAccount, '_omni_is_live_now', return_value=False):
            data = self.api('chat', message='Cho mình gặp nhân viên')
            self.assertFalse(data['liveAvailable'])
            self.assertNotIn('nhân viên sẽ vào chat', data['reply'])
            data = self.api('lead', name='Lê Thu', phone='0987654321')
        self.assertFalse(data['live'])
        conv = self.conv()
        self.assertEqual((conv.name, conv.mode), ('Lê Thu', 'ai'))
        self.assertIn('The visitor left their details outside live chat hours: call them back.',
                      conv.message_ids.mapped('body'))
        self.assertEqual(self.env['isd.ai.chatbot.lead'].search([('phone', '=', '0987654321')]).name, 'Lê Thu')

    def test_widget_without_a_website_account_works_as_before(self):
        self.account.active = False
        self.assertFalse(self.url_open('/isd_ai_chatbot/api/config').json()['liveChat'])
        data = self.api('chat', message='Cho mình gặp nhân viên')
        self.assertFalse(data['liveAvailable'])
        data = self.api('lead', name='Lê Thu', phone='0987654321')
        self.assertFalse(data['live'])
        self.assertFalse(self.env['omnichat.conversation'].search([('platform', '=', 'website')]))
