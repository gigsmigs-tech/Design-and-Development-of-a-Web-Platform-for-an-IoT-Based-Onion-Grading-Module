from flask_sqlalchemy import SQLAlchemy
from flask_migrate import Migrate
from flask_marshmallow import Marshmallow
import marshmallow_sqlalchemy
from flask_mail import Mail

db = SQLAlchemy()
migrate = Migrate()
ma: Marshmallow = Marshmallow()
mail = Mail()
