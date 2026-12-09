(() => {
  const hosts = ['www.liepin.com', 'liepin.com'];
  const text = (root, selector) => {
    const node = root?.querySelector(selector);
    return (node?.innerText ?? node?.textContent ?? '').trim();
  };
  const jobFrom = (href, fields) => {
    const url = new URL(href, location.href);
    const id = url.pathname.match(/^\/job\/(\d{1,30})\.shtml$/)?.[1];
    if (!id || url.protocol !== 'https:' || !hosts.includes(url.host) || !fields.title || !fields.company) {
      return null;
    }
    return { platform: 'liepin', externalId: id, url: `https://www.liepin.com/job/${id}.shtml`, ...fields };
  };

  if (location.protocol !== 'https:' || !hosts.includes(location.host)) {
    return { jobs: [], message: '请切换到猎聘标签页后再导入' };
  }
  const errorTitle = text(document, 'h1') + ' ' + document.title;
  if (/访问受限|安全验证|访问异常|账号异常|验证码/.test(errorTitle)) {
    return { jobs: [], message: '请先在猎聘页面处理访问提示，再手动导入' };
  }
  if (/^\/job\/\d+\.shtml$/.test(location.pathname)) {
    const closed = [...document.querySelectorAll('p,h1,h2,h3,div,span')].find(node =>
      node.getClientRects().length && /^该职位已(?:暂停招聘|停止招聘|下线|关闭)$/.test(node.textContent.trim()));
    if (closed) return {
      jobs: [],
      unavailable: { externalId: location.pathname.match(/\/job\/(\d+)\.shtml/)[1], reason: closed.textContent.trim() },
    };
    const header = document.querySelector('.job-apply-content');
    const intro = document.querySelector('.job-intro-container [data-selector="job-intro-content"], .job-intro-container dd');
    const properties = [...(header?.querySelectorAll('.job-properties > span:not(.split)') || [])];
    const size = [...document.querySelectorAll('.company-info-container .label-box')]
      .find(row => text(row, '.label').includes('人数规模'));
    const job = jobFrom(location.href, {
      title: text(header, '.name-box .name') || text(document, 'h1'),
      company: text(document, '.company-info-container .company-card .name, .job-company .company-name') ||
        text(document, '.recruiter-container .title-box a[href*="/company/"]').replace(/^\s*·\s*/, ''),
      city: properties[0]?.innerText.trim() || '',
      salaryText: text(header, '.name-box .salary'),
      experience: properties[1]?.innerText.trim() || '',
      education: properties[2]?.innerText.trim() || '',
      companySizeText: text(size, '.text'),
      description: intro?.getClientRects().length ? intro.innerText.trim().slice(0, 50000) : '',
    });
    return job
      ? { jobs: [job] }
      : { jobs: [], message: '未读到当前职位名称和公司，请确认职位详情已加载' };
  }

  const jobs = new Map();
  for (const link of document.querySelectorAll('a[href*="/job/"]')) {
    const card = link.closest('.jobCardPcContainer, .job-card-pc-container, .seo-jobcard2-common, .job-list-item, .job-card');
    if (!card || card.closest('[hidden], [aria-hidden="true"]') || !card.getClientRects().length) continue;
    const salary = text(link, '.job-salary, .jobcard2-salary, .salary') ||
      text(card, '._40108qjbMk') ||
      text(link, '._40108ssS8i > span:first-child');
    const job = jobFrom(link.href, {
      title: text(link, '.jobTitleBox > .ellipsis-1, .job-title-box .ellipsis-1, .jobcard2-title, .job-title, .job-name'),
      company: text(card, '.companyName, .company-name, .jobcard2-company-title'),
      city: text(link, '.jobTitleBox > div > .ellipsis-1, .job-dq-box .ellipsis-1, .jobcard2-location, .job-area'),
      salaryText: /\d+\s*[kK千万元]|面议/.test(salary) ? salary : '',
    });
    if (job) jobs.set(job.externalId, job);
  }
  return jobs.size
    ? { jobs: [...jobs.values()] }
    : { jobs: [], message: '没有读到职位卡片。可打开一个猎聘职位详情后再导入' };
})();
