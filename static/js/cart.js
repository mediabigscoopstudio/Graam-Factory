const PRODUCTS = [
  {id:1, name:"Manipuri Moirang Phee Stole", region:"Manipur", price:1899, rating:4.8, reviews:112, image:"stole.webp"},
  {id:2, name:"Alphonso Mango Preserve", region:"Maharashtra", price:449, rating:4.7, reviews:86, image:"mango-preserve.webp"},
  {id:3, name:"Bastar Dhokra Brass Figure", region:"Chhattisgarh", price:1299, rating:4.9, reviews:64, image:"dhokra-figure.webp"},
  {id:4, name:"Guntur Sannam Dried Chillies", region:"Andhra Pradesh", price:249, rating:4.6, reviews:97, image:"dried-chillies.webp"},
  {id:5, name:"Jaipur Blue Pottery Vase", region:"Rajasthan", price:1599, rating:4.8, reviews:73, image:"blue-pottery-vase.webp"},
  {id:6, name:"Channapatna Wooden Toy Set", region:"Karnataka", price:699, rating:4.7, reviews:58, image:"wooden-toys.webp"},
  {id:7, name:"Kutch Embroidered Sling Bag", region:"Gujarat", price:899, rating:4.8, reviews:104, image:"embroidered-bag.webp"},
  {id:8, name:"Tanjore Brass Diya Lamp", region:"Tamil Nadu", price:2499, rating:4.9, reviews:41, image:"brass-diya.webp"},
];

const grid = document.getElementById('productGrid');
if(grid){
  grid.innerHTML = PRODUCTS.map(p => `
    <div class="product-card border lift shadow-sm">
      <div class="product-thumb">
        <img src="/static/images/products/${p.image}" alt="${p.name}">
        <button aria-label="Add to wishlist" class="wish-btn">♡</button>
      </div>
      <div class="product-body">
        <p class="product-region">${p.region}</p>
        <p class="product-name">${p.name}</p>
        <div class="product-rating"><span>★ ${p.rating}</span><span class="count">(${p.reviews})</span></div>
        <div class="product-footer">
          <span class="product-price">₹${p.price.toLocaleString('en-IN')}</span>
          <button onclick="addToCart(${p.id})" class="add-btn press">Add +</button>
        </div>
      </div>
    </div>
  `).join('');
}

let cart = {};

function addToCart(id){
  cart[id] = (cart[id] || 0) + 1;
  renderCart();
  toggleCart(true);
}
function changeQty(id, delta){
  cart[id] = (cart[id] || 0) + delta;
  if(cart[id] <= 0) delete cart[id];
  renderCart();
}

function renderCart(){
  const items = Object.entries(cart);
  const count = items.reduce((s,[,q]) => s+q, 0);
  document.getElementById('cartCount').textContent = count;

  const container = document.getElementById('cartItems');
  if(items.length === 0){
    container.innerHTML = `<div class="empty-cart"><span class="icon">🛒</span><p>Your cart is empty.<br>Add something made with heart.</p></div>`;
  } else {
    container.innerHTML = items.map(([id, qty]) => {
      const p = PRODUCTS.find(x => x.id == id);
      return `<div class="cart-item">
        <div class="cart-item-thumb"><img src="/static/images/products/${p.image}" alt="${p.name}"></div>
        <div class="cart-item-info">
          <p class="cart-item-name">${p.name}</p>
          <p class="cart-item-region">${p.region}</p>
          <div class="qty-row">
            <button onclick="changeQty(${id},-1)" class="qty-btn">−</button>
            <span style="font-size:14px;width:18px;text-align:center;">${qty}</span>
            <button onclick="changeQty(${id},1)" class="qty-btn">+</button>
          </div>
        </div>
        <span class="cart-item-price">₹${(p.price*qty).toLocaleString('en-IN')}</span>
      </div>`;
    }).join('');
  }

  const subtotal = items.reduce((s,[id,qty]) => s + PRODUCTS.find(x=>x.id==id).price*qty, 0);
  document.getElementById('cartSubtotal').textContent = `₹${subtotal.toLocaleString('en-IN')}`;
  document.getElementById('checkoutSubtotal').textContent = `₹${subtotal.toLocaleString('en-IN')}`;
  document.getElementById('checkoutTotal').textContent = `₹${(subtotal+49).toLocaleString('en-IN')}`;
}

function toggleCart(open){
  document.getElementById('cartDrawer').classList.toggle('open', open);
  document.getElementById('cartOverlay').classList.toggle('open', open);
}

function openCheckout(){
  if(Object.keys(cart).length === 0) return;
  toggleCart(false);
  document.getElementById('checkoutModal').classList.add('open');
  document.getElementById('checkoutStep').classList.remove('hidden');
  document.getElementById('successStep').classList.add('hidden');
}
function closeCheckout(){
  document.getElementById('checkoutModal').classList.remove('open');
}
function placeOrder(e){
  e.preventDefault();
  const orderNum = 'GF-' + Math.floor(100000 + Math.random()*900000);
  document.getElementById('orderNumber').textContent = orderNum;
  document.getElementById('checkoutStep').classList.add('hidden');
  document.getElementById('successStep').classList.remove('hidden');
  cart = {};
  renderCart();
}

renderCart();
