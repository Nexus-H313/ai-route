from pathlib import Path
import sys
sys.path.insert(0, str(Path('outputs/gemini-route').resolve()))
import browser_check as b

partial = b._net_report({'score':None,'dns':'检测中','udp':'检测中','props':{'地区':'—'}})
assert partial['status']=='unavailable' and 'score' not in partial
assert 'score' not in b._net_report({'score':0,'device':{'时区':'America/Los_Angeles'}})
zero = b._net_report({'score':0, 'flags':{'VPN':'检测到'}})
assert zero['score'] == 0 and zero['status'] == 'partial'
redacted = b._net_report({'dns':'可能泄露 192.0.2.17','udp':'2001:db8::12','score':None})
assert not redacted['items']

class Client:
    proxy=(7654,'local-test-token')
    session='tab'
    challenged_requests=set()
    authenticated=False
    def _send(self,method,p): self.sent=p
for source,orig,allowed in [('Server','http://127.0.0.1:7654',False),('Proxy','https://ip.net.coffee',False),
                           ('Proxy','http://127.0.0.1:7653',False),('Proxy','http://127.0.0.1:7654',True)]:
 c=Client()
 b.PrivateBrowser._network_event(c,{'method':'Fetch.authRequired','sessionId':'tab',
   'params':{'requestId':'r','authChallenge':{'source':source,'origin':orig}}})
 assert ('password' in c.sent['authChallengeResponse'])==allowed
if allowed:
 b.PrivateBrowser._network_event(c,{'method':'Fetch.authRequired','sessionId':'tab',
   'params':{'requestId':'r','authChallenge':{'source':'Proxy','origin':orig}}})
 assert c.sent['authChallengeResponse']['response']=='CancelAuth'
print('Browser result and authority checks passed')
