import os,requests,time,sys
API='http://localhost:8001/api'
A=requests.post(API+'/auth/admin/login',json={'email':os.environ['ADMIN_EMAIL'],'password':os.environ['ADMIN_PASSWORD']}).json()['token']
H={'Authorization':'Bearer '+A}
def setfree(v):
  s=requests.get(API+'/admin/career/settings',headers=H).json()['settings']; s['tools']['ai_resume_writer']['free_access']=v
  requests.put(API+'/admin/career/settings',headers=H,json={k:s[k] for k in ('tools','limits','period_days','addons')}).raise_for_status()
setfree(True)
try:
  c=requests.post(API+'/auth/login',json={'email':'test@jobradar.com','password':'Test@12345'}).json()
  C={'Authorization':'Bearer '+c['token']}
  requests.post(API+'/career/consent',headers=C)
  t=time.time()
  r=requests.post(API+'/career/ai-writer/sessions',headers=C,json={'resume_type':'experienced','target_role':'Travel Consultant','personal':{'full_name':'Test Candidate','email':'test@jobradar.com'},'story':'i work in travel agency in delhi from 2021. i do flight booking on amadeus, hotel booking, make holiday package for customers, handle complaints. i manage 2 junior staff.'},timeout=150)
  print(r.status_code, round(time.time()-t)); s=r.json()['session']
  print(s['messages'][-1]['text'][:300]);print(s['questions']);print([x['title'] for x in s['draft']])
  r=requests.post(API+f"/career/ai-writer/sessions/{s['session_id']}/message",headers=C,json={'text':'I handle about 40 bookings a week. Sales target achieved 110% in 2024. Make the summary shorter.'},timeout=150)
  s=r.json()['session'];print(r.status_code,s['messages'][-1]['text'][:300], s['ready'])
  print(requests.get(API+'/career/usage',headers=C).json()['usage']['resume_generation'])
  r=requests.post(API+f"/career/ai-writer/sessions/{s['session_id']}/approve",headers=C,json={'template':'modern'});print(r.status_code,r.json())
  rid=r.json()['resume_id'];res=requests.get(API+f'/career/resumes/{rid}',headers=C).json()['resume'];print(res['source'],res['template'],res['title'])
  print(requests.post(API+f'/career/resumes/{rid}/download-link',headers=C,json={'format':'pdf'}).status_code)
  print([x['content'][:200] for x in res['sections'] if 'EXPER' in x['title']])
finally:
  setfree(False)
