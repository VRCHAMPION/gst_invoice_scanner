let allInvoices = [];
let filteredInvoices = [];
let sortCol = 'created_at';
let sortDesc = true;
let vendors = [];

document.addEventListener('DOMContentLoaded', async () => {
    const user = await window.authReady;
    if (!user || !user.company_id) {
        showHistoryError('Could not establish workspace session. Sign in and try again.');
        return;
    }
    setupFilters();
    setupSorting();
    setupBulkExport();
    setupAdvancedFilters();
    await Promise.all([fetchVendors(), fetchInvoices()]);
});

function showHistoryError(message) {
    document.getElementById('skeletonState').style.display = 'none';
    document.querySelector('.table-container').style.display = 'none';
    document.getElementById('emptyState').style.display = 'none';
    const error = document.getElementById('historyError');
    error.querySelector('span').textContent = message;
    error.style.display = 'block';
}

let historyRequest = 0;
let currentPage = 1, totalPages = 0, serverTotal = 0;
let activeParams = null;

async function fetchVendors() {
    try {
        const response = await apiFetch(getApiUrl('/api/vendors'));
        if (!response.ok) {
            console.error('Failed to fetch vendors');
            return;
        }
        
        vendors = await response.json();
        populateVendorDropdown();
    } catch (error) {
        console.error('Error fetching vendors:', error);
    }
}

function populateVendorDropdown() {
    const vendorFilter = document.getElementById('vendorFilter');
    
    // Clear existing options except the first one
    while (vendorFilter.options.length > 1) {
        vendorFilter.remove(1);
    }
    
    // Add vendor options
    vendors.forEach(vendor => {
        const option = document.createElement('option');
        option.value = vendor.gstin;
        option.textContent = `${vendor.name} (${vendor.gstin})`;
        vendorFilter.appendChild(option);
    });
}

async function fetchInvoices(page = 1) {
    const requestId = ++historyRequest;
    document.getElementById('historyError').style.display = 'none';
    const skeletonState = document.getElementById('skeletonState');
    const tableContainer = document.querySelector('.table-container');
    
    try {
        // Build query parameters from filters
        const params = new URLSearchParams();
        
        const searchQuery = document.getElementById('searchInput')?.value.trim();
        if (searchQuery) {
            params.append('q', searchQuery);
        }
        
        const statusFilter = document.getElementById('statusFilter')?.value;
        if (statusFilter) {
            params.append('status', statusFilter);
        }
        
        const vendorFilter = document.getElementById('vendorFilter')?.value;
        if (vendorFilter) {
            params.append('vendor', vendorFilter);
        }
        
        const dateFrom = document.getElementById('dateFromFilter')?.value;
        if (dateFrom) {
            params.append('date_from', dateFrom);
        }
        
        const dateTo = document.getElementById('dateToFilter')?.value;
        if (dateTo) {
            params.append('date_to', dateTo);
        }
        
        const amountMin = document.getElementById('amountMinFilter')?.value;
        if (amountMin) {
            params.append('amount_min', amountMin);
        }
        
        const amountMax = document.getElementById('amountMaxFilter')?.value;
        if (amountMax) {
            params.append('amount_max', amountMax);
        }
        
        params.set('limit', '50');
        params.set('page', String(page));
        params.set('sort', sortCol);
        params.set('descending', String(sortDesc));
        
        const url = getApiUrl('/api/invoices') + '?' + params.toString();
        const response = await apiFetch(url, {cache:'no-store'});
        
        if (!response.ok) throw new Error('FAILED TO FETCH INVOICES');
        
        const payload = await response.json();
        if (requestId !== historyRequest) return;
        // /api/invoices returns a paginated object {items, total, page, pages}
        const data = Array.isArray(payload) ? payload : (payload.items || []);
        
        // Trust backend payload entirely. Database determines FAILED/SUCCESS natively now.
        allInvoices = data.map(inv => {
            return { ...inv, status: inv.status || 'PROCESSING' };
        });
        
        filteredInvoices = [...allInvoices];
        currentPage = payload.page;
        totalPages = payload.pages;
        serverTotal = payload.total;
        activeParams = new URLSearchParams(params);
        if (currentPage > totalPages && totalPages > 0) return fetchInvoices(totalPages);
        updateStats(payload);
        document.getElementById('pageIndicator').textContent = `Page ${totalPages ? currentPage : 0} of ${totalPages}`;
        document.getElementById('previousPage').disabled = currentPage <= 1;
        document.getElementById('nextPage').disabled = currentPage >= totalPages;

        // Hide skeleton, show real table
        if (skeletonState) skeletonState.style.display = 'none';
        if (tableContainer) tableContainer.style.display = 'block';

        renderTable();
    } catch (error) {
        if (requestId !== historyRequest) return;
        showHistoryError('Could not load history. ' + error.message);
    }
}

function updateStats(payload) {
    const statTotal = document.getElementById('statTotal');
    const statSuccess = document.getElementById('statSuccess');
    const statFailed = document.getElementById('statFailed');
    
    // We use the absolute total from DB pagination if available
    const total = payload.total;
    const failedCount = payload.failed_count;
    const successCount = payload.success_count;
    
    statTotal.textContent = total;
    statFailed.textContent = failedCount;
    
    const rate = total === 0 ? 0 : Math.round((successCount / total) * 100);
    statSuccess.textContent = `${rate}%`;
}

function renderTable() {
    const tbody = document.getElementById('historyTableBody');
    const emptyState = document.getElementById('emptyState');
    const recordCount = document.getElementById('recordCount');
    const tableEl = document.getElementById('historyTable');
    
    tbody.innerHTML = '';
    recordCount.textContent = serverTotal;

    if (filteredInvoices.length === 0) {
        tableEl.style.display = 'none';
        emptyState.style.display = 'block';
        return;
    }

    tableEl.style.display = 'table';
    emptyState.style.display = 'none';

    filteredInvoices.forEach(inv => {
        const row = document.createElement('tr');
        row.dataset.id = inv.id;
        
        // Status Pill HTML - handle all status types
        let pillClass = '';
        let statusText = inv.status;
        
        if (inv.status === 'SUCCESS' || inv.status === 'APPROVED') {
            pillClass = 'pill-success';
            statusText = inv.status === 'APPROVED' ? 'APPROVED' : 'SUCCESS';
        } else if (inv.status === 'FAILED' || inv.status === 'REJECTED') {
            pillClass = 'pill-failed';
            statusText = inv.status === 'REJECTED' ? 'REJECTED' : 'FAILED';
        } else if (inv.status === 'PROCESSING' || inv.status === 'PENDING_REVIEW') {
            pillClass = 'pill-processing';
            statusText = inv.status === 'PENDING_REVIEW' ? 'PENDING REVIEW' : 'PROCESSING';
        }
        
        const pillHtml = `<span class="status-pill ${pillClass}">${esc(statusText)}</span>`;

        row.innerHTML = `
            <td class="data-font" style="color: var(--blue); font-weight: 800;">#${esc(inv.id)}</td>
            <td style="font-weight: 800; font-family: var(--display); font-size: 1.1rem; color: var(--ink);">${esc((inv.seller_name || 'UNKNOWN').toUpperCase())}</td>
            <td class="data-font" style="color: var(--ink); font-weight: 800;">${formatCurrency(inv.total)}</td>
            <td>${pillHtml}</td>
            <td class="data-font" style="color: var(--muted);">${formatDate(inv.invoice_date)}</td>
            <td class="data-font" style="color: var(--muted); font-size: 0.85rem;">${esc(formatScanTime(inv.created_at))}</td>
            <td style="text-align: center;">
                <button class="delete-history-btn" style="background: none; border: none; cursor: pointer; padding: 4px;" title="Delete Invoice">
                    <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="var(--red)" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                        <path d="M3 6h18"></path><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"></path>
                    </svg>
                </button>
            </td>
        `;
        
        row.addEventListener('click', () => viewInvoiceDetail(inv));
        
        // Delete button listener
        const deleteBtn = row.querySelector('.delete-history-btn');
        deleteBtn.addEventListener('click', async (e) => {
            e.stopPropagation(); // Prevent viewing invoice details
            if (!confirm('Are you sure you want to permanently delete this invoice?')) return;
            
            try {
                const response = await apiFetch(getApiUrl(`/api/invoices/${inv.id}`), { method: 'DELETE' });
                if (!response.ok) {
                    const err = await response.json();
                    throw new Error(err.detail || 'Failed to delete invoice');
                }
                
                await fetchInvoices(currentPage);
            } catch (error) {
                alert('ERROR DELETING INVOICE: ' + error.message);
            }
        });
        
        tbody.appendChild(row);
    });
}

function setupFilters() {
    document.getElementById('previousPage').addEventListener('click', () => fetchInvoices(currentPage - 1));
    document.getElementById('nextPage').addEventListener('click', () => fetchInvoices(currentPage + 1));
    const input = document.getElementById('searchInput');
    const statusFilter = document.getElementById('statusFilter');
    const vendorFilter = document.getElementById('vendorFilter');
    const dateFromFilter = document.getElementById('dateFromFilter');
    const dateToFilter = document.getElementById('dateToFilter');
    const amountMinFilter = document.getElementById('amountMinFilter');
    const amountMaxFilter = document.getElementById('amountMaxFilter');

    // Debounce function to avoid too many API calls
    let debounceTimer;
    function debounceFilter() {
        clearTimeout(debounceTimer);
        debounceTimer = setTimeout(() => {
            fetchInvoices();
        }, 500);
    }

    // Attach event listeners
    input.addEventListener('input', debounceFilter);
    statusFilter.addEventListener('change', () => fetchInvoices());
    vendorFilter.addEventListener('change', () => fetchInvoices());
    dateFromFilter.addEventListener('change', () => fetchInvoices());
    dateToFilter.addEventListener('change', () => fetchInvoices());
    amountMinFilter.addEventListener('input', debounceFilter);
    amountMaxFilter.addEventListener('input', debounceFilter);
}

function setupAdvancedFilters() {
    const toggleBtn = document.getElementById('toggleFiltersBtn');
    const advancedPanel = document.getElementById('advancedFilters');
    const clearBtn = document.getElementById('clearFiltersBtn');
    
    toggleBtn.addEventListener('click', () => {
        if (advancedPanel.style.display === 'none') {
            advancedPanel.style.display = 'block';
            toggleBtn.textContent = 'Hide Filters';
        } else {
            advancedPanel.style.display = 'none';
            toggleBtn.textContent = 'More Filters';
        }
    });
    
    clearBtn.addEventListener('click', () => {
        document.getElementById('searchInput').value = '';
        document.getElementById('statusFilter').value = '';
        document.getElementById('vendorFilter').value = '';
        document.getElementById('dateFromFilter').value = '';
        document.getElementById('dateToFilter').value = '';
        document.getElementById('amountMinFilter').value = '';
        document.getElementById('amountMaxFilter').value = '';
        fetchInvoices();
    });
}

function setupSorting() {
    const headers = document.querySelectorAll('.sortable');
    headers.forEach(header => {
        header.addEventListener('click', () => {
            const col = header.dataset.sort;
            if (sortCol === col) {
                sortDesc = !sortDesc;
            } else {
                sortCol = col;
                sortDesc = true;
            }
            
            headers.forEach(h => h.querySelector('.sort-icon').textContent = '▼');
            header.querySelector('.sort-icon').textContent = sortDesc ? '▼' : '▲';
            
            fetchInvoices();
        });
    });
}

async function fetchAllMatching(params, expectedTotal) {
    const result = new Map();
    const query = new URLSearchParams(params);
    query.set('limit', '200');
    for (let page = 1; page <= Math.ceil(expectedTotal / 200); page++) {
        query.set('page', String(page));
        const response = await apiFetch(getApiUrl('/api/invoices') + '?' + query.toString());
        if (!response.ok) throw new Error('Could not export page ' + page);
        const data = await response.json();
        if (data.total !== expectedTotal) throw new Error('History changed; refresh and retry export.');
        for (const item of data.items) result.set(item.id, item);
    }
    if (result.size !== expectedTotal) throw new Error('History changed; refresh and retry export.');
    return [...result.values()];
}

function setupBulkExport() {
    const bulkExportBtn = document.getElementById('bulkExportBtn');
    
    bulkExportBtn.addEventListener('click', async () => {
        if (!serverTotal || !activeParams) {
            alert('NO INVOICES TO EXPORT');
            return;
        }

        const confirmed = confirm(`Export all ${serverTotal} matching invoice(s) to CSV?`);
        if (!confirmed) return;

        bulkExportBtn.disabled = true;
        bulkExportBtn.textContent = 'Exporting...';

        try {
            const records = await fetchAllMatching(activeParams, serverTotal);
            // Create CSV content
            const csvRows = [];
            
            // Header
            csvRows.push([
                'Invoice ID',
                'Invoice Number',
                'Seller Name',
                'Seller GSTIN',
                'Buyer Name',
                'Buyer GSTIN',
                'Invoice Date',
                'Subtotal',
                'CGST',
                'SGST',
                'IGST',
                'Total',
                'Status',
                'Scanned At'
            ].join(','));

            // Data rows
            records.forEach(inv => {
                const row = [
                    inv.id || '',
                    csvCell(inv.invoice_number),
                    csvCell(inv.seller_name),
                    csvCell(inv.seller_gstin),
                    csvCell(inv.buyer_name),
                    csvCell(inv.buyer_gstin),
                    csvCell(inv.invoice_date),
                    inv.subtotal || 0,
                    inv.cgst || 0,
                    inv.sgst || 0,
                    inv.igst || 0,
                    inv.total || 0,
                    inv.status || '',
                    csvCell(formatScanTime(inv.created_at))
                ];
                csvRows.push(row.join(','));
            });

            const csvContent = csvRows.join('\n');
            const blob = new Blob([csvContent], { type: 'text/csv;charset=utf-8;' });
            const url = window.URL.createObjectURL(blob);
            
            const today = new Date().toISOString().split('T')[0];
            const filename = `invoices_export_${today}.csv`;
            
            const a = document.createElement('a');
            a.href = url;
            a.download = filename;
            document.body.appendChild(a);
            a.click();
            document.body.removeChild(a);
            window.URL.revokeObjectURL(url);

        } catch (error) {
            console.error('Export error:', error);
            alert('EXPORT FAILED: ' + error.message);
        } finally {
            bulkExportBtn.disabled = false;
            bulkExportBtn.textContent = 'Export All';
        }
    });
}

async function viewInvoiceDetail(invoiceSummary) {
    try {
        const response = await apiFetch(getApiUrl(`/api/invoices/${encodeURIComponent(invoiceSummary.id)}`));
        if (!response.ok) throw new Error('Unable to retrieve invoice details');
        sessionStorage.setItem('lastScanResults', JSON.stringify(await response.json()));
        window.location.href = 'results.html';
    } catch (error) { alert(error.message); }
}


// Quote a CSV cell and neutralise spreadsheet formulas (=, +, -, @, tab, CR)
function csvCell(value) {
    let v = String(value ?? '');
    if (/^[=+\-@\t\r]/.test(v)) v = "'" + v;
    return `"${v.replace(/"/g, '""')}"`;
}
