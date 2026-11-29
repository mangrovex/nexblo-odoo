{
    "name": "Nexblo: Conector Fabric Gateway",
    "summary": "Cola transaccional y confirmación de eventos en Hyperledger Fabric",
    "version": "19.0.1.0.0",
    "category": "Technical",
    "author": "MangroveX, Manexware",
    "maintainer": "Manexware",
    "website": "https://mangrovex.github.io/nexblo/",
    "license": "LGPL-3",
    "depends": ["base"],
    "external_dependencies": {"python": ["requests"]},
    "data": [
        "security/fabric_queue_security.xml",
        "security/ir.model.access.csv",
        "data/fabric_queue_cron.xml",
    ],
    "installable": True,
}
