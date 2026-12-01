# Run inside the throwaway Chatwoot's rails container (rails runner): one account, one administrator, one API-channel inbox whose webhook points at the harness's
# receiver, and one account-level webhook. Prints one JSON line. Synthetic names only (example.invalid); the password comes from the environment.
account = Account.create!(name: 'AOS real-service QA')
u = User.new(name: 'QA Operator', email: 'qa.operator@example.invalid', password: ENV.fetch('QA_PW'), password_confirmation: ENV.fetch('QA_PW'))
u.skip_confirmation!
u.save!
AccountUser.create!(account: account, user: u, role: :administrator)
channel = Channel::Api.create!(account: account, webhook_url: ENV.fetch('INBOX_HOOK'))
inbox = Inbox.create!(account: account, channel: channel, name: 'QA API inbox')
InboxMember.create!(user: u, inbox: inbox)
hook = Webhook.create!(account: account, name: 'qa-account-hook', url: ENV.fetch('ACCOUNT_HOOK'),
                       subscriptions: %w[message_created message_updated conversation_created conversation_status_changed conversation_updated])
puts({ account_id: account.id, inbox_id: inbox.id, inbox_secret: channel.secret, token: u.access_token.token, user_id: u.id, webhook_secret: hook.secret }.to_json)
