"""
Demo & Sample Datasets Generator for 1-Click User Activation.
Generates realistic, structured CSV datasets for Retail and Pharmacy domains.
"""
import io
import random
from datetime import datetime, timedelta

def get_demo_csv(dataset_type: str = "retail") -> tuple[str, io.BytesIO]:
    """
    Returns (filename, BytesIO_buffer) for the chosen sample dataset.
    """
    if dataset_type == "pharmacy":
        return _generate_pharmacy_inventory()
    return _generate_retail_sales()


def _generate_retail_sales() -> tuple[str, io.BytesIO]:
    filename = "Sample_Retail_Sales.csv"
    
    headers = [
        "Order_ID", "Order_Date", "Customer_City", "Customer_Gender",
        "Product_Category", "Product_Name", "Quantity",
        "Unit_Price_PKR", "Total_Revenue_PKR", "COGS_PKR",
        "Gross_Profit_PKR", "Payment_Method"
    ]
    
    products = [
        ("Electronics", "Wireless Bluetooth Headphones", 4500, 2800),
        ("Electronics", "Smart Fitness Band", 6200, 3900),
        ("Electronics", "Fast Charging Power Bank 20000mAh", 3800, 2400),
        ("Electronics", "RGB Mechanical Keyboard", 7500, 4800),
        ("Electronics", "Portable Bluetooth Speaker", 5200, 3300),
        ("Apparel", "Premium Cotton Oxford Shirt", 2800, 1400),
        ("Apparel", "Slim-Fit Denim Jeans", 3500, 1800),
        ("Apparel", "Breathable Sports Tracksuit", 4200, 2200),
        ("Apparel", "Casual Polo T-Shirt", 1950, 950),
        ("Apparel", "Classic Leather Wallet", 1600, 750),
        ("Groceries", "Super Basmati Rice 5kg", 2400, 1950),
        ("Groceries", "Pure Cold Pressed Mustard Oil 1L", 1150, 850),
        ("Groceries", "Imported Instant Coffee 200g", 2100, 1600),
        ("Groceries", "Organic Blossom Honey 500g", 1450, 1000),
        ("Groceries", "Dark Roast Green Tea 100 Bags", 850, 600),
        ("Home Appliances", "Digital Air Fryer 4.5L", 18500, 13200),
        ("Home Appliances", "Electric Glass Kettle 1.8L", 3400, 2200),
        ("Home Appliances", "Heavy Weight Dry Iron", 4800, 3100),
        ("Health & Beauty", "Hydrating Face Cleanser 150ml", 1250, 650),
        ("Health & Beauty", "SPF 50 Sunscreen Fluid 60ml", 1850, 950),
    ]
    
    cities = ["Karachi", "Lahore", "Islamabad", "Rawalpindi", "Faisalabad", "Multan", "Peshawar"]
    genders = ["Male", "Female"]
    payment_methods = ["Online Card", "Cash on Delivery", "JazzCash", "Easypaisa", "Bank Transfer"]
    
    rows = []
    base_date = datetime(2026, 9, 1)
    
    # Deterministic generation for clean consistency
    rng = random.Random(42)
    
    for i in range(1, 101):
        order_id = f"ORD-{10000 + i}"
        days_offset = rng.randint(0, 85)
        order_date = (base_date + timedelta(days=days_offset)).strftime("%Y-%m-%d")
        city = rng.choice(cities)
        gender = rng.choice(genders)
        cat, prod, unit_price, unit_cogs = rng.choice(products)
        qty = rng.choices([1, 2, 3, 4, 5], weights=[50, 30, 12, 5, 3])[0]
        
        revenue = qty * unit_price
        cogs = qty * unit_cogs
        profit = revenue - cogs
        payment = rng.choice(payment_methods)
        
        rows.append([
            order_id, order_date, city, gender, cat, prod,
            str(qty), str(unit_price), str(revenue), str(cogs), str(profit), payment
        ])
    
    output = io.StringIO()
    output.write(",".join(headers) + "\n")
    for r in rows:
        escaped_row = [f'"{cell}"' if "," in cell else cell for cell in r]
        output.write(",".join(escaped_row) + "\n")
    
    bio = io.BytesIO(output.getvalue().encode("utf-8"))
    bio.seek(0)
    return filename, bio


def _generate_pharmacy_inventory() -> tuple[str, io.BytesIO]:
    filename = "Sample_Pharmacy_Inventory.csv"
    
    headers = [
        "Item_Code", "Medicine_Name", "Therapeutic_Category",
        "Dosage_Form", "Stock_Units", "Reorder_Level", "Expiry_Date",
        "Days_To_Expiry", "Unit_Purchase_Cost_PKR", "Unit_Retail_Price_PKR",
        "Manufacturer", "Status"
    ]
    
    medicines = [
        ("MED-101", "Panadol 500mg", "Analgesic / Antipyretic", "Tablet", 650, 100, 45, 3.20, 4.00, "GSK"),
        ("MED-102", "Augmentin 625mg", "Antibiotic", "Tablet", 180, 40, 120, 32.50, 38.00, "GSK"),
        ("MED-103", "Brufen 400mg", "NSAID / Pain Relief", "Tablet", 420, 80, 240, 4.50, 5.50, "Abbott"),
        ("MED-104", "Flagyl 400mg", "Antimicrobial", "Tablet", 310, 60, 360, 3.80, 4.70, "Sanofi"),
        ("MED-105", "Risek 40mg (Omeprazole)", "Gastro / Antacid", "Capsule", 260, 50, 180, 28.00, 34.00, "Getz Pharma"),
        ("MED-106", "Lipitor 20mg (Atorvastatin)", "Cardiovascular", "Tablet", 140, 30, 420, 42.00, 50.00, "Pfizer"),
        ("MED-107", "Softin 10mg (Loratadine)", "Antihistamine", "Tablet", 290, 50, 310, 8.50, 11.00, "Hilton Pharma"),
        ("MED-108", "Glucophage 500mg", "Antidiabetic", "Tablet", 520, 100, 510, 4.10, 5.20, "Merck"),
        ("MED-109", "Calpol 120mg/5ml", "Pediatric Analgesic", "Syrup 60ml", 95, 25, 60, 95.00, 115.00, "GSK"),
        ("MED-110", "Klaricid 250mg/5ml", "Pediatric Antibiotic", "Suspension", 45, 20, 85, 410.00, 480.00, "Abbott"),
        ("MED-111", "Ventolin Inhaler 100mcg", "Respiratory", "Inhaler", 70, 20, 400, 320.00, 375.00, "GSK"),
        ("MED-112", "Cac-1000 Plus Effervescent", "Calcium & Vitamin C", "Effervescent Tab", 160, 40, 210, 260.00, 310.00, "GSK"),
        ("MED-113", "Surbex-Z", "Multivitamin & Zinc", "Tablet", 340, 60, 290, 18.00, 22.50, "Abbott"),
        ("MED-114", "Loprin 75mg (Aspirin)", "Cardiovascular", "Tablet", 580, 100, 550, 2.10, 2.80, "Bosch"),
        ("MED-115", "Arinac Forte", "Cold & Flu", "Tablet", 410, 70, 75, 7.80, 9.50, "Abbott"),
        ("MED-116", "Disprin 300mg", "Analgesic", "Dispersible Tab", 720, 120, 30, 1.80, 2.30, "Reckitt"),
        ("MED-117", "Amoxil 500mg", "Antibiotic", "Capsule", 190, 40, 190, 12.00, 14.50, "GSK"),
        ("MED-118", "Entamizole", "Antiprotozoal", "Tablet", 380, 60, 330, 6.20, 7.80, "Abbott"),
        ("MED-119", "Hydryllin", "Cough & Cold", "Syrup 120ml", 120, 30, 110, 115.00, 135.00, "Searle"),
        ("MED-120", "Zyrtec 10mg (Cetirizine)", "Allergy Relief", "Tablet", 220, 40, 440, 9.00, 11.50, "GSK"),
    ]
    
    current_date = datetime(2026, 11, 26)
    rows = []
    
    for item in medicines:
        code, name, cat, dosage, stock, reorder, days_exp, cost, retail, mfr = item
        exp_date = (current_date + timedelta(days=days_exp)).strftime("%Y-%m-%d")
        
        status = "Normal"
        if days_exp <= 60:
            status = "Near Expiry Alert"
        elif stock <= reorder:
            status = "Low Stock Warning"
            
        rows.append([
            code, name, cat, dosage, str(stock), str(reorder),
            exp_date, str(days_exp), str(cost), str(retail), mfr, status
        ])
    
    output = io.StringIO()
    output.write(",".join(headers) + "\n")
    for r in rows:
        escaped_row = [f'"{cell}"' if "," in cell else cell for cell in r]
        output.write(",".join(escaped_row) + "\n")
        
    bio = io.BytesIO(output.getvalue().encode("utf-8"))
    bio.seek(0)
    return filename, bio
