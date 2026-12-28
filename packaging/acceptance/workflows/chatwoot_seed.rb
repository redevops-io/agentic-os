# Run inside the throwaway Chatwoot's rails container (rails runner): one account, one administrator and one API-channel inbox.
# Prints one JSON line. Synthetic names only (example.invalid); the password comes from the environment. (After the real-service
# tier of the integration branch, packaging/acceptance/real_services/chatwoot_seed.rb, without its webhooks.)
account = Account.create!(name: 'Workflow templates QA')
u = User.new(name: 'QA Operator', email: 'qa.operator@example.invalid', password: ENV.fetch('QA_PW'), password_confirmation: ENV.fetch('QA_PW'))
u.skip_confirmation!
u.save!
AccountUser.create!(account: account, user: u, role: :administrator)
channel = Channel::Api.create!(account: account)
inbox = Inbox.create!(account: account, channel: channel, name: 'Workflow QA inbox')
InboxMember.create!(user: u, inbox: inbox)
puts({ account_id: account.id, inbox_id: inbox.id, token: u.access_token.token, user_id: u.id }.to_json)
