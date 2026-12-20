// This expression runs in each visible frame. A qid is valid only until the next read.
// Assign semantic keys in Python so replacement nodes can be reconciled across reads.
prefix => {
  const clean = s => String(s || '').replace(/\s+/g, ' ').trim()
  const text = e => clean(e && (e.innerText ?? e.textContent))
  const parent = el => el?.parentElement || el?.getRootNode?.().host
  const byId = (e, id) => id && (e.getRootNode().getElementById?.(id) || document.getElementById(id))
  const aria = (e, attr='aria-labelledby') => clean((e?.getAttribute(attr) || '').split(/\s+/).map(id => text(byId(e, id))).join(' '))
  const roots = [document]
  for (const root of roots) for (const e of root.querySelectorAll('*')) if (e.shadowRoot) roots.push(e.shadowRoot)
  const all = sel => roots.flatMap(root => [...root.querySelectorAll(sel)])
  for (const e of all('[data-bot-qid]')) {
    e.removeAttribute('data-bot-qid')
    e.removeAttribute('data-bot-opt')
  }
  const visible = e => !!(e?.getClientRects().length && e.getBoundingClientRect().height &&
    getComputedStyle(e).visibility !== 'hidden' && getComputedStyle(e).display !== 'none')
  const modal = all('dialog[open], [role=dialog][aria-modal=true]').filter(d => visible(d) &&
    !d.closest('[class*=iti__]') && !/cookie|tracking preferences/i.test(text(d).slice(0,100)) &&
    d.querySelector('input:not([type=hidden]), textarea, select, [contenteditable=true], [role=radiogroup]')).pop()
  const excluded = 'nav, [role=search], [inert], [hidden], [aria-hidden=true], .grecaptcha-badge, [class*=recaptcha i], [class*=hcaptcha i], [class*=oda-chat], [class*=chat-widget i], [id*=chat-widget i], [class*=cookie-banner i], [class*=newsletter i], [class*=job-alert i], [class*=iti__dropdown], [role=listbox]'
  const trap = /honeypot|(?:^|\W)hp[_-]|_hp\w*|leave (?:this |it )?(?:field )?(?:blank|empty)|do not (?:fill|complete) (?:in )?this|^(?:ask me something|link to this job|search(?: jobs)?|keyword|job alerts?)$|(?:g-recaptcha|h-captcha|cf-turnstile)-response/i
  const owners = all('form')
  const suppressed = form => {
    const marker=clean([form.id,form.name,form.getAttribute('aria-label'),form.getAttribute('class'),form.getAttribute('action')].join(' '))
    const s=clean(text(form)).slice(0,320)
    if(/newsletter|subscribe(?:r| to)|job[ _-]?alerts?|search[ _-]?(?:jobs|vacancies)|marketing[-_ ]signup|request[-_ ]?demo|site[-_ ]?search/i.test(marker))return true
    if(!form.querySelector('input[type=file]') && /^(?:newsletter|subscribe to|sign up (?:to|for)|receive .*job alerts|search jobs|request a demo|join (?:our|the) mailing list)/i.test(s))return true
    return !!(form.closest('footer,[role=contentinfo]') && !form.querySelector('input[type=file]') && !/apply|application/i.test(marker))
  }
  const excludedForms=new Set(owners.filter(suppressed))
  for(const [i,f] of owners.entries()){
    f.setAttribute('data-radar-owner',String(i))
    f.toggleAttribute('data-radar-excluded',excludedForms.has(f))
  }
  const skip = e => {
    if(excludedForms.has(e.form||e.closest('form')))return true
    if (e.disabled || e.matches(':disabled,[aria-disabled=true]') || (e.readOnly && !e.matches('[role=combobox],[aria-haspopup=listbox]'))) return true
    const choice = e.matches('input[type=radio],input[type=checkbox]')
    const special = choice || e.type === 'file'
    if (!special && !visible(e)) return true
    if (e.matches('[aria-hidden=true],[hidden]') && !special) return true
    if (trap.test([e.name,e.id,e.autocomplete,e.placeholder,e.getAttribute('aria-label'),text(e.closest('label'))].join(' '))) return true
    let inModal = !modal
    for (let a=e, i=0; a && i<65; a=parent(a),i++) {
      if (a===modal) inModal = true
      if(a.matches('spl-dropdown-search,oc-apply-with-resume,oc-profile-photo,oc-profile-image,oc-avatar,oc-avatar-upload'))return true
      if (a!==e && a.matches(excluded)) return true
      if (special && a!==e && getComputedStyle(a).display==='none' && !a.matches('[class*=visually-hidden], [class*=sr-only]')) return true
    }
    if (choice && !visible(e) && ![...(e.labels||[])].some(visible) && !visible(e.closest('[role=radio],[role=checkbox]'))) return true
    return !inModal
  }
  const heading = 'h1,h2,h3,h4,h5,h6,legend,[role=heading],[class*=section-title i],[class*=sectionheader i],[class*=section-header i]'
  const section = el => {
    for (let e=el,i=0;e&&i<32;e=parent(e),i++) {
      for (let s=e.previousElementSibling;s;s=s.previousElementSibling) {
        const h = s.matches(heading) ? s : [...s.querySelectorAll(heading)].pop()
        if (h && visible(h) && text(h)) return text(h).slice(0,120)
      }
    }
    return ''
  }
  const labelNode = el => el.labels?.[0] || el.closest('label') ||
    (el.id && el.getRootNode().querySelector('label[for="'+CSS.escape(el.id)+'"]')) || null
  const labelText = el => {
    if (!el) return ''
    if (!el.querySelector('select, textarea, [role=listbox], .dropdown-results, [contenteditable=true], [role=alert], .error, button')) return text(el)
    const copy = el.cloneNode(true)
    copy.querySelectorAll('input,select,textarea,button,[role=listbox],.dropdown-container,.dropdown-results,[contenteditable=true],[role=alert],.error,script,style').forEach(e=>e.remove())
    return clean(copy.textContent)
  }
  const labelled = el => labelText(labelNode(el)) || aria(el) || clean(el.getAttribute('aria-label'))
  const hint = el => clean(el.placeholder || el.getAttribute('data-placeholder') || '')
  const labels = 'label,legend,h2,h3,h4,h5,[role=heading],.label,[class*=question-title i],[class*=form-label i],[class*=field-label i],[class*=posting-question i],[class*=application-label i]'
  const field = 'input:not([type=hidden]),textarea,select,[contenteditable=true],[role=combobox]'
  // Use the nearest local heading or the preceding question, never the first label of an entire form.
  const nearby = el => {
    for (let e=el,i=0;e&&i<8;e=parent(e),i++) {
      if (e.matches('body, form, section')) break
      const prev = e.previousElementSibling
      if (prev && prev.matches(labels) && !prev.matches('label[for]') && !prev.querySelector(field) && text(prev)) return prev
      const p = parent(e)
      if (!p || p.matches('body, form') || p.querySelectorAll(field).length>3) continue
      for(const l of p.querySelectorAll(':scope > label, :scope > legend, :scope > h3, :scope > h4, :scope > .label, :scope > div > label, :scope > div > .label, :scope > [class*=question-title i], :scope > [class*=field-label i]')) {
        if(l.htmlFor && l.control && l.control!==el) continue
        if(text(l) && text(l).length<440 && !l.querySelector('input:not([type=hidden]),select,textarea')) return l
      }
    }
    return null
  }
  const localBlock = el => {
    for(let a=parent(el),i=0;a&&i<8;a=parent(a),i++){
      if(a.matches('body, form, html') || a.querySelectorAll(field).length>3) break
      if(a.matches('fieldset,[role=group],.form-element,.field-wrapper,.form-group,[class*=application-question],li,[class*=file-upload],careers-ui-upload-document-control') || a.querySelector(':scope > label, :scope > legend, :scope > h3, :scope > [class*=label i]')) return a
    }
    return parent(el)
  }
  const star = s => /[*✱✳✻✽]\s*required\b|(?:^|\s)required\s*[.:]?\s*$|(?:^|\s)[*✱✳✻✽]|[*✱✳✻✽]\s*$|\(required\)/i.test(s || '')
  const marked = e => !!(e && (e.required || e.getAttribute('aria-required')==='true' || e.matches('.required,.is-required,[class*="_required_"], [class*="--required"],[data-required="true"]') ||
    /[*✱✳✻✽]/.test(getComputedStyle(e,'::after').content+getComputedStyle(e,'::before').content)))
  const required = (e, q, lab) => !!(marked(e) || marked(lab) || star(q) || star(labelText(lab)) ||
    (lab && lab.querySelector('.required,[title=Required i]')) || e.closest('b-single-select.required,b-input.required,b-chip-input.required,b-currency-value-select.required,[role=radiogroup][aria-required=true],fieldset[aria-required=true]'))
  const identity = e => e.name || e.getAttribute('data-testid') || e.id || e.getAttribute('autocomplete') || ''
  const out = [], tagged = new Set()
  const push = (nodes,kind,q,opts=[],lab=null,block=null,extra={}) => {
    q=clean(q)
    if(trap.test(q) || /^email address without domain$/i.test(q) || nodes.some(e=>tagged.has(e))) return
    const e=nodes[0], qid=prefix+out.length
    // SmartRecruiters renders the accessible label and required flag on a web-component
    // host. Do not infer a question from the previous field or from raw option values.
    for (let host=e,depth=0; host && depth<12;host=parent(host),depth++){
      if (host.matches('spl-radio-group') && kind==='radio'){
        q=text(host)||host.getAttribute('aria-label')||q
        opts=nodes.map((el,i)=>clean(el.getAttribute('label')||el.getAttribute('aria-label')||opts[i]))
        lab=host;block=host
        extra.required=marked(host)||nodes.some(marked)
        extra.name=host.id||host.getAttribute("name")||""
        break
      }
      if (host.matches('spl-checkbox') && kind==='checkbox'){
        q=text(host)||host.getAttribute('label')||host.getAttribute('aria-label')||q
        opts=[q]
        lab=host;block=host
        extra.required=marked(host)||marked(e)
        break
      }
      if(host.matches('spl-multiselect-autocomplete,spl-autocomplete') && kind==='combobox'){
        const question=text(host)||host.getAttribute('aria-label')||''
        if(question)q=question.replace(/^select /i,'')
        lab=host;block=host
        extra.required=marked(host)||marked(e)
        if(host.localName==='spl-multiselect-autocomplete')extra.multiple=true
        break
      }
    }
    block=block || localBlock(e)
    const context = text(block).slice(0,200)
    const desc = aria(e,'aria-describedby') || text(block?.querySelector(':scope > small, :scope > .hint, :scope > [class*=description i]'))
    if(kind!=='file')q=q.replace(/(?:[✱*]\s*)?required\.?$/i, m=>/^[✱*]/.test(m)?'*':m)
    const hasChips=kind==='chips' && e.closest('b-chip-input,mat-chip-grid,[data-chip-input]')?.querySelector('b-chip,mat-chip-row,mat-chip,[data-chip]')
    const issue = nodes.some(n=>n.getAttribute('aria-invalid')==='true' || (!hasChips && n.willValidate && n.validity?.valid===false))
    const msg = issue ? aria(e,'aria-errormessage') || e.validationMessage || text(block?.querySelector('[role=alert],.error,[class*=field-error]')) : ''
    nodes.forEach((n,i)=>{n.setAttribute('data-bot-qid',qid);n.setAttribute('data-bot-opt',String(i));tagged.add(n)})
    const owner=e.form||e.closest('form')
    out.push({qid,kind,owner:owner?.getAttribute('data-radar-owner') || '',question:q,description:desc.slice(0,450),section:section(e),context,options:opts,
      required:nodes.some(n=>required(n,q,lab)),elementId:e.id||'',name:identity(e),
      maxlength:e.maxLength>0?e.maxLength:null,placeholder:hint(e),autocomplete:e.autocomplete||'',
      invalid:issue,error:clean(msg).slice(0,180),...extra})
  }
  const nativeChoice = 'input[type=checkbox],input[type=radio]'
  const scopeOf = e => e.closest('spl-radio-group,fieldset,[role=radiogroup],[role=group],.application-question,[class*=question-wrapper i]') || e.form || e.getRootNode()
  const choiceLabel = e => {
    const w = e.closest('[role=radio],[role=checkbox]')
    return labelText(labelNode(e)) || text(w) || clean(e.getAttribute('aria-label')) || aria(e) ||
      text(e.nextElementSibling?.matches('label,span') && e.nextElementSibling) || text(e) || clean(e.value)
  }
  const groupTitle = (nodes,opts) => {
    // A description often sits between a required label and a custom Yes/No button group.
    // Give an explicit, unique question heading in the same field priority over sibling prose.
    const fieldEntry=nodes[0].closest('.ashby-application-form-field-entry,[data-field-entry-id],.form-group,.form-element,[role=radiogroup]')
    if(fieldEntry && nodes.every(n=>fieldEntry.contains(n))) {
      const headings=[...fieldEntry.querySelectorAll(':scope > label,:scope > legend,:scope > .ashby-application-form-question-title,:scope > [class*=question-title i]')]
        .filter(h=>!h.querySelector(field) && text(h) && !opts.includes(text(h)) && (!h.control || nodes.includes(h.control)))
      const foreign=Array.from(fieldEntry.querySelectorAll(field+',input[type=radio],input[type=checkbox],button[aria-pressed]')).some(n=>!nodes.includes(n) && visible(n))
      if(headings.length===1 && !foreign)return [text(headings[0]),headings[0],fieldEntry]
    }
    for(let p=parent(nodes[0]),i=0;p&&i<9;p=parent(p),i++) {
      if(!nodes.every(n=>p.contains(n))) continue
      if(p.matches('form,body,html')) break
      const title = aria(p) || clean(p.getAttribute('aria-label'))
      if(title && !opts.includes(title))return [title,p,p]
      for(const l of p.querySelectorAll(labels+', [class*=question i], [class*=title i], [class*=label i], [class*=prompt i]')) {
        if(nodes.some(n=>l.contains(n)||n.contains(l)) || l.querySelector(field) || l.control && !nodes.includes(l.control))continue
        const t=text(l)
        if(t && t.length<500 && !opts.some(o=>o===t||o+' *'===t) && !l.closest('[role=radio],[role=checkbox]'))return [t,l,p]
      }
      const prev=p.previousElementSibling
      if(prev && !prev.matches('[class*=description i],.hint,[class*=help-text i]') && !prev.querySelector(field) && text(prev) && !opts.includes(text(prev)) && text(prev).length<440 && !prev.matches('button, [role=radio]'))return [text(prev),prev,parent(p)]
      if(p.matches('fieldset,[role=radiogroup],.application-question') && text(p)){
        let t=text(p)
        for(const opt of opts) if(opt)t=t.replace(opt,' ')
        if(clean(t))return [clean(t),p,p]
      }
    }
    return ['',null,null]
  }
  const choices=all(nativeChoice+',[role=radio],[role=checkbox],[role=switch]').filter(e=>!e.querySelector(nativeChoice) && !skip(e))
  for (const e of choices) {
    if(tagged.has(e)) continue
    const kind = e.matches('input[type=radio],[role=radio]')?'radio':'checkbox'
    const scope=scopeOf(e)
    let group=choices.filter(n=>scopeOf(n)===scope && n.matches(kind==='radio'?'input[type=radio],[role=radio]':'input[type=checkbox],[role=checkbox],[role=switch]') &&
      (n===e || (kind==='radio' && scope.matches?.('spl-radio-group')) || (e.name && n.name===e.name) || (!n.name && !e.name && (scope.matches?.('fieldset,[role=radiogroup]') || (kind==='radio' && parent(n)===parent(e))))))
    if(kind==='checkbox' && scope.matches?.('fieldset.ashby-application-form-input-checkbox-group,fieldset[data-checkbox-group]') && scope.querySelector(':scope > label,:scope > legend')) {
      group=choices.filter(n=>scopeOf(n)===scope && n.matches('input[type=checkbox],[role=checkbox]'))
    }
    if(group.length===1 && scope.matches?.('fieldset') && scope.querySelector('legend') && !scope.querySelector('fieldset') && !e.required) {
      const options = choices.filter(n=>scopeOf(n)===scope && n.type===e.type)
      if(options.length>1 && !options.some(n=>n.required) && kind==='checkbox' && !/consent|privacy|terms/i.test(text(scope)))group=options
    }
    if(group.length===1 && kind==='checkbox' && e.parentElement?.parentElement?.querySelector('button') &&
       ['yes','no'].every(v=>[...e.parentElement.parentElement.querySelectorAll('button')].some(b=>text(b).toLowerCase()===v))) continue
    const opts=group.map(choiceLabel)
    let [q,lab,block]=groupTitle(group,opts)
    if(group.length===1 && kind==='checkbox') {
      const legend=e.closest('fieldset')?.querySelector('legend')
      q=(legend && text(legend) && !opts[0].includes(text(legend)) ? text(legend)+' — ':'')+(opts[0]||q)
      lab=legend||labelNode(e)
      block=localBlock(e)
    }
    if(group.length>1 && scope.matches?.('fieldset,[role=group],[role=radiogroup]')) {
      const title=scope.querySelector(':scope > .ashby-application-form-question-title, :scope > legend')
      if(title && text(title) && !title.querySelector(field) && !opts.includes(text(title))) {
        q=text(title);lab=title;block=scope
      }
    }
    push(group,kind,q||identity(e),opts,lab,block)
  }
  const controlSelector=field+', [role=textbox][contenteditable], [contenteditable=""], button[aria-haspopup=listbox], [role=button][aria-haspopup=listbox], b-single-select [role=button][aria-haspopup=true]'
  for(const e of all(controlSelector)){
    if(tagged.has(e)||skip(e)||e.matches('input[type=button],input[type=image],input[type=submit],input[type=reset],input[type=checkbox],input[type=radio],input[type=hidden],input[type=range],input[type=color]')) continue
    if(e.matches('[role=combobox]') && !e.matches('input,select') && e.querySelector('input:not([type=hidden])'))continue
    if(e.isContentEditable && parent(e)?.isContentEditable)continue
    let kind=e.isContentEditable?'richtext':e.tagName==='SELECT'?'select':(e.type||'text').toLowerCase()
    if(kind!=='select' && (e.matches('[role=combobox],[aria-haspopup=listbox],b-single-select [aria-haspopup=true]') || e.hasAttribute('aria-autocomplete'))) kind='combobox'
    // Some location widgets use a text query, a list of suggestions and a separate selected record.
    const locationPicker=kind==='text' && e.matches('input') &&
      !!e.parentElement?.querySelector(':scope > input[type=hidden][name=selectedLocation]') &&
      !!e.parentElement?.querySelector('.dropdown-results')
    if(locationPicker)kind='combobox'
    if(e.closest('b-chip-input, mat-chip-grid, [data-chip-input]')) kind='chips'
    // React Select's extra text box validates the real picker; it is never a second question.
    if(kind==='text' && !e.name && !e.id && e.parentElement?.querySelector('[role=combobox]') && (!visible(e)||e.tabIndex<0||e.getBoundingClientRect().width<3))continue
    const near = nearby(e)
    let lab=labelNode(e)||near, block=localBlock(e)
    let q=labelled(e)||labelText(near)
    if(kind==='combobox' && e.matches('button,[role=button]') && near && labelText(near))q=labelText(near)
    if(kind==='combobox' && e.matches('button,[role=button]') && text(e) && q.endsWith(text(e)))q=clean(q.slice(0,-text(e).length))
    if(kind==='combobox' && !lab && near)lab=near
    const opts=kind==='select'?[...e.options].filter(o=>!o.disabled && o.value!=='' && !/^[-–\s]*(?:select|please select|choose)(?:\s|\.|…|$)/i.test(text(o))).map(text).filter(Boolean):[]
    const id=identity(e).replace(/([a-z])([A-Z])/g,'$1 $2').replace(/[_./-]/g,' ')
    if(kind==='file'){
      let name=''
      for(let p=parent(e),i=0;p&&i<11;p=parent(p),i++){
        if(p.matches('form,body') || p.querySelectorAll('input[type=file]').length>1)break
        if(p.matches('[role=group],.file-upload,.file-upload-field,.form-element,careers-ui-upload-document-control') || /resume|résumé|\bcv\b|cover (?:letter|note)|transcript|profile (?:picture|photo)|autofill/i.test(text(p))){
          block=p
          const head=p.querySelector('legend, [class*=label i],h2,h3,h4')
          name=aria(p)||p.getAttribute('aria-label')||text(head)||text(p).split(/attach|choose file|upload file|drop (?:a )?file|browse files/i)[0]
          if(!name && /resume|cover.?letter/i.test(id))name=id
          if(name && name.length<115){lab=head||p;break}
        }
      }
      const chain=[]
      for(let a=parent(e),i=0;a&&i<12;a=parent(a),i++)if(a.localName.includes('-'))chain.push(a.localName.replaceAll('-',' '))
      if(!q||/^(attach|upload|choose|replace|file[- ]?input|browse|select file|drop)/i.test(q))q=clean((name&&name.length<120?name:'')||id||chain.join(' ')||q)
      const local=(name+' '+q+' '+id).toLowerCase()
      if(!/autofill|easy apply/.test(local)){
        if(/cover[ -]?letter/.test(local))q='Cover letter'
        else if(/(?:^|[^a-z])(?:resume|résumé|cv)(?=[^a-z]|$)/i.test(local))q='Resume'
        else if(/transcript/.test(local))q='Transcript'
      }
      if(trap.test(q)||trap.test(section(e))||trap.test(text(block).slice(0,16)))continue
      push([e],kind,q,[],lab,block,{section:clean(section(e)+' '+chain.join(' ')),required:!!(required(e,q,lab) || marked(block)||block?.querySelector('.required,[title=Required i]') || star(text(block).slice(0,70)))})
      continue
    }
    if(e.closest('b-currency-value-select') && kind==='combobox' || /salary.?currency/i.test(id) || (opts.length>2 && opts.some(o=>/Pound Sterling|United Kingdom Pound|British Pound|^GBP\b/i.test(o)) && opts.some(o=>/\b(?:USD|US Dollar)\b/i.test(o))))q='Salary currency'
    else if(opts.length && opts.some(o=>/^hourly$/i.test(o)) && opts.some(o=>/^(?:yearly|annually)$/i.test(o)))q='Salary period'
    if(!q && hint(e) && !/^(?:type here|select|start typing|choose|enter (?:text|answer)|search)/i.test(hint(e)))q=hint(e)
    if(!q && e.autocomplete && !/^(?:off|on)$/.test(e.autocomplete))q=e.autocomplete.replace(/-/g,' ')
    if(!q){
      for(let p=parent(e),i=0;p&&i<5;p=parent(p),i++){
        if(p.matches('form,body')||p.querySelectorAll(field).length>1)break
        const s=clean((p.innerText||'').split('\n').map(clean).find(v=>v && v!==e.value && !opts.includes(v) && v.length>2))
        if(s && s.length<350 && !/^(select|choose|this field is required|please enter)/i.test(s)){q=s;break}
      }
    }
    if(!q)q=id||hint(e)
    if(kind==='combobox' || kind==='text'){
      const local=e.closest('.ashby-application-form-field-entry,.pad-v-3,.form-element')
      const title=local?.querySelector('label, .label, [class*=question-title]')
      if(title && (!lab || marked(title)))lab=title
    }
    q=q.replace(/^(open (?:the )?(?:drop-down|dropdown) list for )/i,'').replace(/\s*[–-]\s*select\s*[–-]?\s*$/i,'')
    if (kind==='combobox' && /^country code$/i.test(e.getAttribute('aria-label')||''))q='Phone country code'
    if (e.id==='hiring-manager-message-input')q='Message to the hiring team'
    if(kind==='combobox' && e.id==='country' && (e.closest('[class*=phone-input]')||/phone/i.test(section(e))))q='Phone country code'+(star(q)?' *':'')
    if(kind==='tel' && e.getAttribute('role')==='spinbutton')kind='text'
    if(kind==='text' && e.closest('b-currency-value-select') && /desiredSalary/i.test(e.id))q='Desired salary'
    push([e],kind,q,opts,lab,block,{location_picker:locationPicker,multiple:!!(e.multiple||e.getAttribute('aria-multiselectable')==='true')})
  }
  // File choosers created on click, plus explicit Yes/No toggles. Navigation is never a field.
  for(const e of all('button,[role=button]')){
    if(tagged.has(e)||skip(e)||(e.form && e.type==='submit')||!(/^(?:add file|attach(?: file)?|upload (?:file|cv|resume|cover letter)|choose file)\s*[*✱]?$/i.test(text(e))))continue
    let p=parent(e)
    for(let i=0;p&&i<7;p=parent(p),i++){
      if(p.matches('form,body')||p.querySelector('input[type=file]'))break
      const l=p.querySelector('.label,legend,h3,label')
      const q=text(l)||text(e)
      if(!/autofill/i.test(q) && /resume|résumé|\bcv\b|cover letter|transcript/i.test(q)){
        push([e],'file',q,[],l,p,{chooser:true});break
      }
    }
  }
  for(const e of all('button,[role=button]')){
    if(tagged.has(e)||skip(e)||(e.form && e.type==='submit')||/^(?:play|mute|fullscreen|pause|share|volume|stop)$/i.test(text(e))||(!e.hasAttribute('aria-pressed')&&!/^(yes|no)$/i.test(text(e))))continue
    for(let p=parent(e),i=0;p && i<4 && !p.matches('body,form');p=parent(p),i++){
      const btns=[...p.querySelectorAll('button,[role=button]')].filter(b=>visible(b)&&!b.disabled&&!tagged.has(b))
      if(btns.length<2 || btns.length>8 || btns.some(b=>b.form && b.type==='submit'))continue
      const opts=btns.map(text)
      if(!opts.every(o=>o && o.length<80) || !((btns.length===2 && opts.every(o=>/^(yes|no)$/i.test(o))) || btns.every(b=>b.hasAttribute('aria-pressed'))))continue
      const [q,l,b]=groupTitle(btns,opts)
      if(q){push(btns,'buttons',q,opts,l,b);break}
    }
  }
  return out
}
